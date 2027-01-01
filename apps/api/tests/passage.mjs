// Used by test_passage.py: what the page would mark. In: { file, page, passage }. Out: the marked words.
import { readFileSync } from "node:fs";

const page = new URL("../app/page/", import.meta.url);
// PDF.js wants these for drawing. Only the text is read here.
globalThis.DOMMatrix = globalThis.Path2D = globalThis.ImageData = class {};
const { getDocument, GlobalWorkerOptions } = await import(new URL("pdfjs/pdf.min.mjs", page));
GlobalWorkerOptions.workerSrc = new URL("pdfjs/pdf.worker.min.mjs", page).href;
// As data, because Node takes a .js file without a package.json for the older kind of module
const { findPassage } = await import(`data:text/javascript,${encodeURIComponent(readFileSync(new URL("passage.js", page), "utf8"))}`);

const input = JSON.parse(readFileSync(0, "utf8"));
const pdf = await getDocument({ data: new Uint8Array(readFileSync(input.file)), verbosity: 0 }).promise;
const { items } = await (await pdf.getPage(input.page)).getTextContent();
const pieces = items.map((i) => i.str);
console.log(JSON.stringify(findPassage(pieces, input.passage).map(({ piece, start, end }) => pieces[piece].slice(start, end))));
process.exit();
