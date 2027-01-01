// Finds a passage in the text of a PDF page. No browser needed, so the tests run it in Node.

// Passages have joined lines and hyphens (_clean in rag/parse.py), so spaces, hyphens and invisible characters do not count.
// NFKD makes "ﬁ" equal to "fi", and "é" equal to "e" with a separate accent.
const plain = (text) => text.normalize("NFKD").replace(/[\s\p{Pd}\p{Cf}]/gu, "");

// Shorter parts could be on the page by chance, for example "Yes" or "Page 3".
const ENOUGH = 20;

// `pieces` are the texts on the page, in order. Returns what to mark as [{ piece, start, end }], or [] when unsure.
export function findPassage(pieces, passage) {
  let page = "";
  const from = []; // for each character in `page`: where it is in `pieces`
  pieces.forEach((text, piece) => {
    let start = 0;
    for (const character of text) {
      const end = start + character.length, kept = plain(character);
      for (let i = 0; i < kept.length; i++) from.push({ piece, start, end });
      page += kept;
      start = end;
    }
  });
  const once = (text) => {
    const at = text ? page.indexOf(text) : -1;
    return at >= 0 && page.indexOf(text, at + 1) < 0 ? [[at, at + text.length]] : [];
  };
  let found = once(plain(passage));
  // It can continue on the next page, or have its parts in another order: then look for each paragraph
  if (!found.length) found = passage.split(/\n{2,}/).map(plain).filter((p) => p.length >= ENOUGH).flatMap(once);

  const marks = new Map();
  for (const [first, last] of found) {
    for (const { piece, start, end } of from.slice(first, last)) {
      const mark = marks.get(piece);
      if (mark) Object.assign(mark, { start: Math.min(mark.start, start), end: Math.max(mark.end, end) });
      else marks.set(piece, { piece, start, end });
    }
  }
  return [...marks.values()];
}
