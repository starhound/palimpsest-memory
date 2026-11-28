// Bundled provider artwork; no third-party image request or browser credential.
const BASE='/local_ui_assets/providers/';
export const PROVIDER_BRANDS=Object.freeze({
 'google-drive':Object.freeze({name:'Google Drive',src:BASE+'google-drive.png'}),
 onedrive:Object.freeze({name:'Microsoft OneDrive',src:BASE+'onedrive.svg'}),
 github:Object.freeze({name:'GitHub',src:BASE+'github.svg'}),
 gitlab:Object.freeze({name:'GitLab',src:BASE+'gitlab.svg'}),
});
export function providerBrand(provider){
 const key=String(provider??'').toLowerCase().replaceAll('_','-').replaceAll(' ','-');
 return PROVIDER_BRANDS[{'drive':'google-drive','google':'google-drive','gdrive':'google-drive','microsoft-onedrive':'onedrive','one-drive':'onedrive'}[key]||key]||null;
}
