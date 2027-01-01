# PDF.js 6.5.438

Unchanged files from the npm package [pdfjs-dist 6.5.438](https://www.npmjs.com/package/pdfjs-dist/v/6.5.438), by Mozilla, under the [Apache License 2.0](LICENSE). The page has no build step, so they are part of the repository. The browser loads them only when a cited PDF page is opened.

| Here | In the package | For |
|---|---|---|
| `pdf.min.mjs`, `pdf.worker.min.mjs` | `legacy/build/` | PDF.js, in the build that also runs in older browsers |
| `standard_fonts/` | `standard_fonts/` | PDFs that do not contain their fonts. Own licences inside. |
| `wasm/` | `wasm/` | JPEG 2000 and JBIG2 pictures, and colours. Own licences inside. |

To update, run `npm pack pdfjs-dist@VERSION`, replace all of these files from the same version, change the number here, run the tests and open a cited page.
