# OpenSuite 0.5.0

This release adds certificate signatures and local document history, and brings
together reliability improvements across OpenPDF, OpenSlides and the desktop
workspace since 0.4.0.

## OpenPDF

- **Certificate signatures:** create a self-signed digital ID (`.p12`), sign a
  PDF with a visible signature field, and inspect the signer, cryptographic
  validity and whether the document has changed since signing. Signature fields
  remain visible on cropped and rotated pages.
- **Local version history:** save named snapshots, restore an earlier document
  state and compare its text with the current document. Restoring keeps a
  snapshot of the current state, and Undo can reverse the restore. Protected
  documents retain encrypted history; unchanged states share snapshot files,
  the newest 20 distinct snapshots are retained, and damaged indexes can recover
  snapshot metadata.
- **Safer saving and Undo:** preserve the open document and its Undo history
  through Save, Optimize and Save version. Failed saves or history reads preserve
  existing snapshots, and file permissions are retained when replacing files.
- **Responsive inspection:** Find, Compare text and Optimize keep the window
  responsive during document work. Find clears stale search results when the
  document changes, and Optimize reuses its estimate when exporting.
- **More reliable editing:** preserve nearby lines during text edits, place
  stamps and other inserted objects correctly on rotated pages, and report
  invalid page lists and unsupported header/footer characters clearly.
- **Bookmarks and forms:** retain existing bookmarks when adding or merging
  them, remove bookmarks for deleted pages, preserve merged form fields when
  splitting a document, and handle grouped fields in XFDF import and export.
- **Privacy tools:** redaction removes form fields and comments beneath the
  redacted area; Remove private data also removes page attachments.

## OpenSlides

- **Reliable autosave:** store text and table edits while typing, flush pending
  edits when the page closes or becomes hidden, and show Saved on this device
  only after the typed content reaches storage. Images are stored separately so
  ordinary autosaves write only changed images.
- **History and comparison:** save and restore named local snapshots, compare
  slide and element changes, and report theme, slide size, layout, image and
  stacking-order changes. Undo begins with the first edit rather than focusing
  a control, preserving Redo when no edit has been made.
- **Safer deck loading:** validate imported and stored decks and report damaged
  data instead of silently replacing it with an empty deck.
- **Export improvements:** PDF and PNG exports include fonts used across the
  deck and offer progress and cancellation. PowerPoint import/export handles
  grouped content and malformed text more reliably, with XML and browser checks.
- **Editing and presentation:** fix slide layout changes, preserve character
  boundaries during long pastes, improve small-text warnings, use an in-app theme
  naming dialog, and enable full screen in the desktop app.

## Downloads and compatibility

- Windows x64: OpenSuite and OpenSlides installers and portable executables,
  plus standalone OpenPDF. Windows OpenPDF includes English OCR.
- Linux x64: OpenSuite AppImage and Debian/Ubuntu package, OpenSlides AppImage,
  and standalone OpenPDF. Linux OCR uses the distribution's `tesseract-ocr`.
- Both platforms include SHA-256 checksum files. All OpenSuite and OpenSlides
  packages now use the same 0.5.0 version.
- Existing Deckforge/OpenSlides decks and legacy inline deck/history records
  remain readable. History snapshots stay on the device where they were saved.
- Builds are unsigned. Windows may display an unknown-publisher warning.

## Certificate signing limits

Self-signed digital IDs work offline but are not automatically trusted by a
certificate authority. Sign as the final step: ordinary saves can invalidate
existing signatures. Timestamping, long-term validation and preserving earlier
certificate signatures when adding another signature are not supported.
Certificate signing uses [pyHanko](https://github.com/MatthiasValvekens/pyHanko).

## Verification

The release workflow runs PDF engine and OCR tests, slide and launcher tests,
browser and PowerPoint XML checks, coverage floors, and packaged application
checks on Windows and Linux. It publishes only after both platform builds pass
and every required download has been attached.

See the [OpenPDF capability details](https://github.com/lukeai-tan/open-suite/blob/v0.5.0/source-code/OpenPDF/README.md)
and [OpenSlides guide](https://github.com/lukeai-tan/open-suite/blob/v0.5.0/source-code/OpenSlides/README.md)
for supported workflows and limits.
