const C="gf-v11";
self.addEventListener("install",e=>self.skipWaiting());
self.addEventListener("activate",e=>e.waitUntil(caches.keys().then(k=>Promise.all(k.filter(x=>x!==C&&x.startsWith("gf-v")).map(x=>caches.delete(x)))).then(()=>self.clients.claim())));
// network first so new games always show; cached copy only when offline
// one saved copy per file: the "?t=..." on the end is dropped, so copies never pile up
self.addEventListener("fetch",e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=="GET"||u.origin!==location.origin)return;
  const key=u.origin+u.pathname;
  e.respondWith(fetch(e.request).then(r=>{if(r.ok){const c=r.clone();e.waitUntil(caches.open(C).then(x=>x.put(key,c)))}return r}).catch(()=>caches.open(C).then(x=>x.match(key)).then(r=>r||Response.error())));
});
