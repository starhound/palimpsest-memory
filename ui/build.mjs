import {build} from 'esbuild';import fs from 'node:fs';
const output=process.env.UI_BUILD_DIR||'../adapters';
fs.mkdirSync(output+'/local_ui_assets/providers',{recursive:true});
for(const file of ['google-drive.png','onedrive.svg','github.svg','gitlab.svg'])fs.copyFileSync('provider-assets/'+file,output+'/local_ui_assets/providers/'+file);
fs.mkdirSync(output+'/local_ui_assets/map',{recursive:true});
for(const file of ['memory-marker.svg','repository-marker.svg'])fs.copyFileSync('map-assets/'+file,output+'/local_ui_assets/map/'+file);
fs.mkdirSync(output+'/local_ui_assets/fonts',{recursive:true});
for(const file of ['inter-latin.woff2','plex-mono-latin-regular.woff2','plex-mono-latin-medium.woff2','plex-mono-latin-semibold.woff2','Inter-OFL.txt','IBM-Plex-Mono-OFL.txt'])fs.copyFileSync('provider-fonts/'+file,output+'/local_ui_assets/fonts/'+file);
await build({entryPoints:['src/App.jsx'],bundle:true,minify:true,format:'iife',target:['es2022'],external:['/local_ui_assets/fonts/*'],outfile:output+'/local_ui_assets/app.min.js',define:{'process.env.NODE_ENV':'"production"'},legalComments:'linked'});
fs.writeFileSync(output+'/local_ui.html',`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign in · Palimpsest</title><link rel="stylesheet" href="/local_ui_assets/app.min.css"><script defer src="/local_ui_assets/app.min.js"></script></head><body><div id="root"></div><noscript>This dashboard requires JavaScript. Your memories remain stored in the engine.</noscript></body></html>
`);
