"use strict";
// The window's image placeholder: the same colored clouds, movement, grain and fade into the finished picture.
const Artwork = (() => {
  const CYCLE = 10000, COLORS = ["#142942", "#541c2b", "#702438", "#091a30"], FRAME = 33;
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  let layers = null, grain = null;

  function surface(width, height) {
    const canvas = document.createElement("canvas");
    canvas.width = width; canvas.height = height;
    return canvas;
  }

  function prepare() {
    if (layers) return;
    layers = COLORS.map(color => {
      const canvas = surface(320, 320), paint = canvas.getContext("2d");
      const glow = paint.createRadialGradient(160, 160, 0, 160, 160, 160);
      glow.addColorStop(0, color); glow.addColorStop(.22, color); glow.addColorStop(1, color + "00");
      paint.fillStyle = glow;
      paint.fillRect(0, 0, 320, 320);
      return canvas;
    });
    grain = surface(256, 256);
    const paint = grain.getContext("2d"), dots = paint.createImageData(256, 256);
    let seed = 71;
    const random = () => (seed = Math.imul(seed, 48271) % 2147483647 >>> 0) / 4294967296;
    for (let at = 0; at < dots.data.length; at += 4) {
      dots.data[at] = dots.data[at + 1] = dots.data[at + 2] = random() > .5 ? 235 : 0;
      dots.data[at + 3] = 3 + Math.floor(random() * 11);
    }
    paint.putImageData(dots, 0, 0);
  }

  function paint(canvas, elapsed) {
    const draw = canvas.getContext("2d"), width = canvas.width, height = canvas.height;
    draw.globalAlpha = 1;
    draw.fillStyle = "#101720";
    draw.fillRect(0, 0, width, height);
    const phase = 2 * Math.PI * elapsed / CYCLE;
    layers.forEach((layer, index) => {
      const angle = phase * (1 + index * .17) + index * 1.7;
      const x = width * (.48 + .34 * Math.sin(angle)), y = height * (.45 + .30 * Math.cos(angle * .83 + index));
      const wide = width * (1.15 + .32 * Math.sin(angle + 1)), tall = height * (1.30 + .30 * Math.cos(angle));
      draw.globalAlpha = .72 + .14 * Math.sin(angle * 1.3);
      draw.drawImage(layer, x - wide / 2, y - tall / 2, wide, tall);
    });
    draw.globalAlpha = .75;
    draw.drawImage(grain, 0, 0, width, height);
    draw.globalAlpha = 1;
    const shade = draw.createLinearGradient(0, height * .65, 0, height);
    shade.addColorStop(0, "rgba(8, 13, 20, 0)"); shade.addColorStop(1, "rgba(8, 13, 20, .57)");
    draw.fillStyle = shade;
    draw.fillRect(0, 0, width, height);
  }

  // One frame that waits, then becomes the picture in the same place.
  class Frame {
    constructor(ratio) {
      prepare();
      this.element = document.createElement("div");
      this.element.className = "generation";
      this.element.style.aspectRatio = String(ratio);
      this.element.setAttribute("role", "img");
      this.canvas = surface(560, Math.max(1, Math.round(560 / ratio)));
      this.label = document.createElement("span");
      this.element.append(this.canvas, this.label);
      this.active = true; this.visible = true; this.elapsed = 0; this.last = null;
      this.element.setAttribute("aria-label", "Generating image…");
      this.watch = new IntersectionObserver(entries => { this.visible = entries[entries.length - 1].isIntersecting; this.move(); });
      this.watch.observe(this.element);
      this.changed = () => this.move();
      still.addEventListener("change", this.changed);
      paint(this.canvas, 0);
      this.move();
    }

    // The browser itself pauses this in a hidden tab.
    move() {
      if (this.waiting || !this.active || !this.visible || still.matches) return;
      this.waiting = requestAnimationFrame(now => {
        this.waiting = null;
        if (this.last === null || now - this.last > 500) this.last = now;
        if (now - this.last >= FRAME) {
          this.elapsed += now - this.last;
          this.last = now;
          paint(this.canvas, this.elapsed);
        }
        this.move();
      });
    }

    stop(status) {
      this.active = false;
      this.label.textContent = status || "";
      if (status) this.element.setAttribute("aria-label", status);
      this.watch.disconnect();
      still.removeEventListener("change", this.changed);
      if (this.waiting) cancelAnimationFrame(this.waiting);
      this.waiting = null;
    }

    // The placeholder keeps moving until the picture has arrived.
    show(picture) {
      this.element.removeAttribute("role");
      this.element.removeAttribute("aria-label");
      const ready = () => { picture.classList.add("shown"); setTimeout(() => this.stop(""), still.matches ? 0 : 650); };
      picture.classList.add("arriving");
      picture.addEventListener("orsi-ready", () => requestAnimationFrame(() => requestAnimationFrame(ready)), { once: true });
      picture.addEventListener("orsi-failed", () => { picture.remove(); this.stop("Preview unavailable"); }, { once: true });
      this.element.append(picture);
    }
  }
  return { Frame };
})();
