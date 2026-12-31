// The photo gallery: the counter, the arrows and the mark on the current thumbnail. Alpine CSP
// build: registered here, used as x-data="gallery". Without JS the strip scrolls by itself, the
// thumbnails are plain anchors, and the arrows stay hidden.
document.addEventListener("alpine:init", () => {
  window.Alpine.data("gallery", () => ({
    current: 1,
    total: 0,
    init() {
      this.total = this.$refs.strip.children.length;
      this.onScroll(); // the address may name a photo (#photo-3)
    },
    onScroll() {
      const strip = this.$refs.strip;
      const width = strip.clientWidth || 1;
      this.current = Math.min(this.total, Math.max(1, Math.round(strip.scrollLeft / width) + 1));
      const thumbs = this.$refs.thumbs;
      if (!thumbs) return;
      thumbs.querySelectorAll("a").forEach((link, i) => {
        if (i + 1 === this.current) link.setAttribute("aria-current", "true");
        else link.removeAttribute("aria-current");
      });
    },
    go(step) {
      const strip = this.$refs.strip;
      strip.scrollTo({ left: (this.current - 1 + step) * strip.clientWidth });
    },
    prev() {
      this.go(-1);
    },
    next() {
      this.go(1);
    },
    get atStart() {
      return this.current <= 1;
    },
    get atEnd() {
      return this.current >= this.total;
    },
    get label() {
      return this.current + " / " + this.total;
    },
  }));
});
