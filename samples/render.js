// Draws the popup-overlay bubble on a 1920x1080 frame with the app's own measurements (OverlayService.java,
// density 2.0) and the player's settings (popup.py: top_start, width 0.45, 17 sp, background #99141A26).
// node render.js <frame.png|none> <out.png> "<text>"
const { createCanvas, loadImage, GlobalFonts } = require('@napi-rs/canvas');
GlobalFonts.registerFromPath(__dirname + '/dl/Roboto.ttf', 'Roboto');
(async () => {
  const [frame, out, text] = process.argv.slice(2);
  const W = 1920, H = 1080, dp = v => Math.round(v * 2);
  const c = createCanvas(W, H), x = c.getContext('2d');
  x.fillStyle = '#000'; x.fillRect(0, 0, W, H);
  if (frame !== 'none') {                                   // letterbox the film frame the way the TV shows it
    const im = await loadImage(frame), s = Math.min(W / im.width, H / im.height);
    const w = Math.round(im.width * s), h = Math.round(im.height * s);
    x.imageSmoothingQuality = 'high';
    x.drawImage(im, Math.round((W - w) / 2), Math.round((H - h) / 2), w, h);
  } else { const g = x.createLinearGradient(0, 0, W, H); g.addColorStop(0, '#d8d0c0'); g.addColorStop(1, '#304060'); x.fillStyle = g; x.fillRect(0, 0, W, H); }
  const size = 34, padH = dp(18), padV = dp(13), maxText = Math.round(W * 0.45) - 2 * padH;
  x.font = `${size}px Roboto`;
  const lines = []; let cur = '';
  for (const w of text.split(/\s+/)) {
    const t = cur ? cur + ' ' + w : w;
    if (x.measureText(t).width <= maxText || !cur) cur = t; else { lines.push(cur); cur = w; }
  }
  if (cur) lines.push(cur);
  const fontH = size * 1.172, lineH = fontH * 1.12, asc = size * 0.928;
  const tw = Math.ceil(Math.max(...lines.map(l => x.measureText(l).width)));
  const bw = tw + 2 * padH, bh = Math.round(lineH * (lines.length - 1) + fontH) + 2 * padV;
  const bx = dp(12), by = Math.round(H * 0.045), r = dp(16), sw = dp(2);
  x.beginPath(); x.roundRect(bx, by, bw, bh, r); x.fillStyle = 'rgba(20,26,38,0.6)'; x.fill();
  x.beginPath(); x.roundRect(bx + sw / 2, by + sw / 2, bw - sw, bh - sw, r - sw / 2); x.lineWidth = sw; x.strokeStyle = '#FFD54F'; x.stroke();
  x.shadowColor = 'rgba(0,0,0,0.9)'; x.shadowBlur = dp(2); x.shadowOffsetY = dp(1);
  x.fillStyle = '#fff'; x.textBaseline = 'alphabetic';
  lines.forEach((l, i) => x.fillText(l, bx + padH, by + padV + asc + i * lineH));
  require('fs').writeFileSync(out, c.toBuffer('image/png'));
  console.log(out, lines.length, 'lines, bubble', bw + 'x' + bh);
})();
