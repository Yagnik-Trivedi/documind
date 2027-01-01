// Shows one page of a PDF and marks a passage in it. app.js loads this file, and PDF.js with it, when a source is opened.
import { getDocument, GlobalWorkerOptions, TextLayer } from "./pdfjs/pdf.min.mjs";
import { findPassage } from "./passage.js";

const here = (path) => new URL(path, import.meta.url).href;
GlobalWorkerOptions.workerSrc = here("pdfjs/pdf.worker.min.mjs");

const div = (className, ...children) => {
  const d = document.createElement("div");
  d.className = className;
  d.append(...children);
  return d;
};

// Sharp on good screens and when zooming in with two fingers, but below the largest canvas that phones allow
function pixels({ width, height }, shown) {
  const wanted = Math.max(shown * devicePixelRatio, 1400) / width;
  return Math.min(wanted, Math.sqrt(16e6 / (width * height)));
}

async function draw(pdf, number, passage, box) {
  const page = await pdf.getPage(number);
  const size = page.getViewport({ scale: 1 });
  const viewport = page.getViewport({ scale: pixels(size, box.clientWidth) });
  const canvas = document.createElement("canvas");
  canvas.width = Math.floor(viewport.width);
  canvas.height = Math.floor(viewport.height);
  canvas.ariaHidden = "true"; // the text layer has the words
  const marks = div("marks"), text = div("text");
  const sheet = div("paper", canvas, marks, text);
  sheet.style.aspectRatio = `${size.width} / ${size.height}`;
  const layer = new TextLayer({ textContentSource: await page.getTextContent(), container: text, viewport: size });
  await Promise.all([page.render({ canvas, viewport }).promise, layer.render()]);
  return {
    sheet,
    // Needs the sheet on the screen, to measure where the words are
    mark() {
      const fit = () => text.style.setProperty("--total-scale-factor", sheet.clientWidth / size.width);
      fit();
      new ResizeObserver(fit).observe(sheet);
      if (!passage) return;
      const words = layer.textDivs, all = sheet.getBoundingClientRect();
      for (const { piece, start, end } of findPassage(words.map((w) => w.textContent), passage)) {
        const range = document.createRange();
        range.setStart(words[piece].firstChild, start);
        range.setEnd(words[piece].firstChild, end);
        for (const r of range.getClientRects()) {
          const m = div("");
          m.style.cssText = `left:${(r.left - all.left) / all.width * 100}%;top:${(r.top - all.top) / all.height * 100}%;`
            + `width:${r.width / all.width * 100}%;height:${r.height / all.height * 100}%`;
          marks.append(m);
        }
      }
      marks.firstChild?.scrollIntoView({ block: "nearest" });
    },
  };
}

// Fills `view`. Rejects when the PDF cannot be shown. `signal` stops it and frees the memory.
export async function showPage(view, file, cited, passage, signal) {
  const loading = getDocument({ url: file, standardFontDataUrl: here("pdfjs/standard_fonts/"), wasmUrl: here("pdfjs/wasm/") });
  signal.addEventListener("abort", () => loading.destroy());
  if (signal.aborted) loading.destroy();
  const pdf = await loading.promise;

  const button = (words, step) => Object.assign(document.createElement("button"), { type: "button", className: "plain", textContent: words, onclick: () => go(now + step) });
  const back = button("Previous page", -1), next = button("Next page", 1);
  const count = Object.assign(document.createElement("span"), { role: "status" });
  const box = div("pages");
  let now = cited;
  async function go(number) {
    back.disabled = next.disabled = true;
    try {
      const { sheet, mark } = await draw(pdf, number, number === cited && passage, box.isConnected ? box : view);
      if (signal.aborted) return;
      now = number;
      count.textContent = `Page ${number} of ${pdf.numPages}`;
      box.replaceChildren(sheet);
      if (!box.isConnected) view.replaceChildren(div("turn", back, count, next), box);
      mark();
    } finally {
      back.disabled = now <= 1;
      next.disabled = now >= pdf.numPages;
    }
  }
  await go(cited);
}
