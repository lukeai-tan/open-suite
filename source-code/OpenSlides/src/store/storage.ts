import { delMany, get, getMany, keys, set, setMany } from 'idb-keyval';
import type { Asset, Deck } from '../model/types';
import { uid } from '../model/factory';
import { flushPendingText, hasPendingText, onPendingText, useEditor } from './editor';
import { createSaveScheduler } from './saveScheduler';
import { isSplitRecord, joinDeck, splitDeck, type DeckRecord } from './deckRecord';

// Decks are stored in the browser's IndexedDB, so the app works fully offline
// and nothing leaves the device unless the user exports a file.
//
// A deck's record (slides, theme, ...) is stored under `deck:<id>` and each of
// its images under `asset:<id>:<assetId>`, so a save writes only the images
// that changed (deckRecord.ts). Decks saved before that hold their images
// inline in the record; they load as they are and are split on their next save.

const deckKey = (id: string) => `deck:${id}`;
const assetPrefix = (deckId: string) => `asset:${deckId}:`;
const assetKey = (deckId: string, assetId: string) => `${assetPrefix(deckId)}${assetId}`;

// Per deck id, the asset objects storage holds under their own keys, as last
// written or loaded by this page. An asset absent here is written on the next save.
const stored = new Map<string, Map<string, Asset>>();

export async function saveDeck(deck: Deck): Promise<void> {
  const written = stored.get(deck.id) ?? new Map<string, Asset>();
  const { record, put, removed } = splitDeck(deck, written);
  // Images first, one per transaction: each put serialises only its own image,
  // so no single main-thread task holds them all. The record that lists them goes last.
  for (const [id, asset] of put) {
    await set(assetKey(deck.id, id), asset);
    written.set(id, asset);
    stored.set(deck.id, written);
  }
  await set(deckKey(deck.id), record);
  stored.set(deck.id, written);
  if (removed.length) {
    await delMany(removed.map((id) => assetKey(deck.id, id)));
    for (const id of removed) written.delete(id);
  }
}

async function readDeck(record: unknown): Promise<Deck | undefined> {
  if (!isSplitRecord(record)) return record as Deck | undefined;
  const r = record as DeckRecord<Deck>;
  const assets = (await getMany(r.assetIds.map((a) => assetKey(r.id, a)))) as (Asset | undefined)[];
  return joinDeck<Asset, Deck>(r, assets);
}

export async function loadDeck(id: string): Promise<Deck | undefined> {
  const record = await get(deckKey(id));
  const deck = await readDeck(record);
  // A split record's images are in storage as loaded; an inline one's are not yet.
  if (deck && isSplitRecord(record)) stored.set(id, new Map(Object.entries(deck.assets)));
  else stored.delete(id);
  return deck;
}

export async function deleteDeck(id: string): Promise<void> {
  await scheduler.forget(id); // an unsaved or failed edit must not store the deck again
  const ownedKeys = (await keys()).filter(
    (k) => typeof k === 'string' && (k.startsWith(versionPrefix(id)) || k.startsWith(versionDeckPrefix(id)) || k.startsWith(assetPrefix(id))),
  );
  await delMany([deckKey(id), ...ownedKeys]);
  stored.delete(id);
}

// Version history: named snapshots of a deck, kept alongside it in IndexedDB.
// Each version is two records: a small one the list reads (label, date, slide
// count) and the deck itself, read only to compare or restore that version.
export interface DeckVersion {
  id: string;
  deckId: string;
  createdAt: number;
  label: string;
  slideCount: number;
}

/** A version keeps a full copy of the deck, so only the newest ones are kept. */
export const MAX_VERSIONS = 20;

const versionPrefix = (deckId: string) => `version:${deckId}:`;
// Must not start with "deck:" or "version:", which listDecks and listVersions scan for.
const versionDeckPrefix = (deckId: string) => `versiondeck:${deckId}:`;

export async function saveVersion(deck: Deck, label = ''): Promise<DeckVersion> {
  const version: DeckVersion = {
    id: uid(),
    deckId: deck.id,
    createdAt: Date.now(),
    label: label.trim(),
    slideCount: deck.slides.length,
  };
  // One transaction, so a version never exists without its deck.
  await setMany([
    [`${versionDeckPrefix(deck.id)}${version.id}`, deck],
    [`${versionPrefix(deck.id)}${version.id}`, version],
  ]);
  // Counting keys is cheap; the records are read only when some must go.
  const count = (await keys()).filter((k) => typeof k === 'string' && k.startsWith(versionPrefix(deck.id))).length;
  if (count > MAX_VERSIONS) {
    const extra = (await listVersions(deck.id)).filter((v) => v.id !== version.id).slice(MAX_VERSIONS - 1);
    for (const old of extra) await deleteVersion(deck.id, old.id);
  }
  return version;
}

export async function listVersions(deckId: string): Promise<DeckVersion[]> {
  const all = (await keys()).filter(
    (k) => typeof k === 'string' && k.startsWith(versionPrefix(deckId)),
  ) as string[];
  const records = (await getMany(all)) as ((DeckVersion & { deck?: Deck }) | undefined)[];
  const versions: DeckVersion[] = [];
  for (const [i, record] of records.entries()) {
    if (!record) continue;
    const { deck, ...version } = record;
    if (deck) {
      // Saved before versions were split in two: move the deck to its own
      // record once. Both writes share a transaction, so an interrupted
      // conversion leaves the old record as it was.
      version.slideCount = deck.slides.length;
      await setMany([
        [`${versionDeckPrefix(deckId)}${version.id}`, deck],
        [all[i], version],
      ]);
    }
    versions.push(version);
  }
  return versions.sort((a, b) => b.createdAt - a.createdAt);
}

/** The deck a version holds; read when the user compares or restores it. */
export async function loadVersionDeck(deckId: string, versionId: string): Promise<Deck | undefined> {
  const deck = (await get(`${versionDeckPrefix(deckId)}${versionId}`)) as Deck | undefined;
  if (deck) return deck;
  // A version saved before the split that has not been listed yet.
  const old = (await get(`${versionPrefix(deckId)}${versionId}`)) as { deck?: Deck } | undefined;
  return old?.deck;
}

export async function deleteVersion(deckId: string, versionId: string): Promise<void> {
  await delMany([`${versionPrefix(deckId)}${versionId}`, `${versionDeckPrefix(deckId)}${versionId}`]);
}

/** A saved deck with the key it is stored under, which is the only name a deck without a usable `id` has. */
export interface StoredDeck {
  key: string;
  deck: Deck;
}

export async function listStoredDecks(): Promise<StoredDeck[]> {
  const all = (await keys()).filter((k) => typeof k === 'string' && k.startsWith('deck:')) as string[];
  const decks = await Promise.all(all.map(async (k) => readDeck(await get(k))));
  return all
    .map((key, i) => ({ key, deck: decks[i] }))
    .filter((e): e is StoredDeck => !!e.deck && Array.isArray(e.deck.slides))
    .sort((a, b) => b.deck.updatedAt - a.deck.updatedAt);
}

export async function listDecks(): Promise<Deck[]> {
  return (await listStoredDecks()).map((e) => e.deck);
}

/** Deletes a saved deck by its storage key, so it works for a deck whose own `id` is missing or wrong. */
export async function deleteStoredDeck(key: string): Promise<void> {
  await deleteDeck(key.slice('deck:'.length));
}

export type SaveStatus = 'saved' | 'saving' | 'error';
let schedulerStatus: SaveStatus = 'saved'; // what the scheduler last reported
// Text typed but not yet in the deck is not saved either (#123).
const status = (): SaveStatus => (schedulerStatus === 'saved' && hasPendingText() ? 'saving' : schedulerStatus);
const listeners = new Set<(s: SaveStatus) => void>();
export function onSaveStatus(fn: (s: SaveStatus) => void) {
  listeners.add(fn);
  fn(status());
  return () => listeners.delete(fn);
}
const emit = () => {
  const s = status();
  listeners.forEach((l) => l(s));
};
function setStatus(s: SaveStatus) {
  schedulerStatus = s;
  emit();
}
onPendingText(emit);

const scheduler = createSaveScheduler<Deck>({
  write: (deck) => saveDeck({ ...deck, updatedAt: Date.now() }),
  onStatus: setStatus,
});

/** Autosaves the open deck while it is edited, and when the page is hidden or closed. */
export function startAutosave() {
  let leavingNow = false;
  const unsubscribe = useEditor.subscribe((state, prev) => {
    const deck = state.deck;
    if (!deck || deck === prev.deck) return;
    if (prev.deck && prev.deck.id !== deck.id) scheduler.open(deck);
    else scheduler.change(deck);
    // Start the write inside the update, so it is not queued behind the re-render it causes.
    if (leavingNow) void flushSave().catch(() => {});
  });
  // A hidden tab can be discarded and a closing one is gone: write pending edits now.
  const leaving = () => {
    leavingNow = true;
    try {
      flushPendingText(); // text still being typed goes into the deck first (#123)
    } finally {
      leavingNow = false;
    }
    void flushSave().catch(() => {});
  };
  const hidden = () => {
    if (document.visibilityState === 'hidden') leaving();
  };
  document.addEventListener('visibilitychange', hidden);
  window.addEventListener('beforeunload', leaving);
  window.addEventListener('pagehide', leaving);
  return () => {
    unsubscribe();
    document.removeEventListener('visibilitychange', hidden);
    window.removeEventListener('beforeunload', leaving);
    window.removeEventListener('pagehide', leaving);
  };
}

/** Writes any unsaved edits now. */
export function flushSave(): Promise<void> {
  return scheduler.flush();
}
