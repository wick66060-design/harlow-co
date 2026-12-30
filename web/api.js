/* Shared API helper: works from server.py, a static file server, or file:// preview.
   When the page is not served by server.py, calls fall back to the local backend. */
(() => {
  const host = location.hostname || '127.0.0.1';
  const backendHost = host;
  const BACKEND = window.HARLOW_API || `http://${backendHost}:8001`;
  const KEY = 'harlow_api_base';
  let base = location.protocol === 'file:' ? BACKEND : '';
  try {
    const saved = sessionStorage.getItem(KEY);
    if (saved && (saved === '' || saved.startsWith('http://'))) base = saved;
  } catch {}

  const withCreds = options => ({ credentials: 'include', ...options });
  const remember = value => {
    base = value;
    try { sessionStorage.setItem(KEY, value); } catch {}
  };

  async function apiFetch(path, options = {}) {
    const opts = withCreds(options);
    if (base) {
      return fetch(base + path, opts);
    }
    try {
      const res = await fetch(path, opts);
      const ctype = res.headers.get('content-type') || '';
      // A static preview server answers /api/* with HTML (404 on GET, 501 on POST).
      if (ctype.includes('application/json')) return res;
    } catch (err) {
      if (location.protocol === 'file:') throw err;
    }
    remember(BACKEND);
    return fetch(base + path, opts);
  }

  window.HarlowAPI_URL = path => base + path;
  window.HarlowAPI_FETCH = apiFetch;

  /* Resize an uploaded image to a small square JPEG data URL for profile photos. */
  window.HarlowPhoto = (file, done, fail) => {
    if (!file || !file.type.startsWith('image/')) return fail && fail('Choose an image file');
    const reader = new FileReader();
    reader.onerror = () => fail && fail('Could not read the image');
    reader.onload = () => {
      const img = new Image();
      img.onerror = () => fail && fail('Could not load the image');
      img.onload = () => {
        const side = Math.min(img.width, img.height);
        const c = document.createElement('canvas');
        c.width = c.height = 320;
        const ctx = c.getContext('2d');
        ctx.drawImage(img, (img.width - side) / 2, (img.height - side) / 2, side, side, 0, 0, 320, 320);
        done(c.toDataURL('image/jpeg', 0.82));
      };
      img.src = reader.result;
    };
    reader.readAsDataURL(file);
  };

  /* Render a QR payload onto a canvas using the bundled qrcode.js generator. */
  window.HarlowQR = (canvas, data) => {
    if (!canvas || !data || typeof qrcode !== 'function') return false;
    try {
      const qr = qrcode(0, 'M');
      qr.addData(data);
      qr.make();
      const ctx = canvas.getContext('2d');
      const n = qr.getModuleCount();
      const cell = Math.floor(canvas.width / (n + 8));
      const size = cell * n;
      const off = Math.floor((canvas.width - size) / 2);
      ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = '#141821';
      for (let r = 0; r < n; r++) for (let c = 0; c < n; c++)
        if (qr.isDark(r, c)) ctx.fillRect(off + c * cell, off + r * cell, cell, cell);
      return true;
    } catch (e) { console.warn('QR render failed', e); return false; }
  };
})();
