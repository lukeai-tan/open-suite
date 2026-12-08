const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {EventEmitter}=require('node:events');

test('desktop permission adapter recognises only owned app frames and denies unrelated capabilities',async()=>{
 const windows=[],handlers={};
 class FakeWindow extends EventEmitter{
  constructor(){super();this.webContents=new EventEmitter();this.webContents.setWindowOpenHandler=()=>{};windows.push(this);}
  loadURL(){return Promise.resolve();}
 }
 let ready;
 const electron={
  app:{getPath:()=>'/fixture',getVersion:()=> '0.4.0',setPath(){},setName(){},on(){},
   whenReady:()=>({then(fn){ready=Promise.resolve().then(fn);}})},
  BrowserWindow:FakeWindow,
  protocol:{registerSchemesAsPrivileged(){},handle(){}},
  ipcMain:{handle(){}},safeStorage:{isEncryptionAvailable:()=>false},
  session:{defaultSession:{
   setPermissionRequestHandler:fn=>{handlers.request=fn;},
   setPermissionCheckHandler:fn=>{handlers.check=fn;},
  }},
 };
 const filename=path.resolve(__dirname,'../source-code/OpenSlides/desktop/main.cjs');
 const context=vm.createContext({
  process:{env:{},argv:[],platform:'linux'},URL,Map,WeakSet,console,
  require:id=>{
   if(id==='electron')return electron;
   if(id==='node:fs')return {mkdirSync(){}};
   if(id==='node:fs/promises')return {readFile:async()=>{throw new Error('No saved key');}};
   if(id==='./anthropic.cjs')return {callAnthropic(){throw new Error('Provider calls forbidden in test');}};
   if(id==='./permissions.cjs')return require('../source-code/OpenSlides/desktop/permissions.cjs');
   return require(id);
  },
  __dirname:path.dirname(filename),
 });
 new vm.Script(fs.readFileSync(filename,'utf8'),{filename}).runInContext(context);
 await ready;
 const ask=(contents,permission,details)=>{
  let answer;handlers.request(contents,permission,value=>{answer=value;},details);return answer;
 };
 const frame={isMainFrame:true,requestingUrl:'deckforge://app/#/present/example'};
 assert.equal(ask(windows[0].webContents,'fullscreen',frame),true);
 const child=new FakeWindow();windows[0].webContents.emit('did-create-window',child);
 assert.equal(ask(child.webContents,'fullscreen',frame),true);
 assert.equal(ask(new EventEmitter(),'fullscreen',frame),false);
 assert.equal(ask(null,'fullscreen',frame),false);
 assert.equal(ask(child.webContents,'fullscreen',{...frame,isMainFrame:false}),false);
 assert.equal(ask(child.webContents,'fullscreen',{...frame,requestingUrl:'https://example.com'}),false);
 for(const permission of ['notifications','media','geolocation','clipboard-read']){
  assert.equal(ask(child.webContents,permission,frame),false);
  assert.equal(handlers.check(child.webContents,permission),false);
 }
 let prevented=false;
 child.webContents.emit('will-navigate',{preventDefault(){prevented=true;}},'https://example.com');
 assert.equal(prevented,true);
});
