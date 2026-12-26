/**
 * The row stream: every strand is a share of the rows in the lake. They arrive
 * out of order, line up at validation, and the rejected share falls away
 * before the rest are packed into query-ready files.
 */

import { el } from './ui.js';

const NS = 'http://www.w3.org/2000/svg';
const STRANDS = 40;
const HEIGHT = 170;

function svg(tag, attrs, children = []) {
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  node.append(...children);
  return node;
}

function gradient(id, stops) {
  // userSpaceOnUse, because a flat strand has no bounding box to scale to.
  return svg('linearGradient', { id, gradientUnits: 'userSpaceOnUse', x1: 0, y1: 0, x2: 1000, y2: 0 },
    stops.map(([offset, color]) => svg('stop', { offset, 'stop-color': color })));
}

/** How many strands fall away. Any rejection shows as at least one. */
export function rejectedStrands(share, strands = STRANDS) {
  if (!(share > 0)) return 0;
  return Math.min(strands, Math.max(1, Math.round(share * strands)));
}

/** Decorative: callers must state the figures in text. */
export function streamArt({ id, rejectedShare, ready = true, empty = false }) {
  const rejected = empty ? 0 : rejectedStrands(rejectedShare);
  const accepted = STRANDS - rejected;
  const raw = '#7f91b5';
  const valid = empty ? raw : '#4a8ff0';
  const done = empty ? raw : ready ? '#f2b04c' : valid;

  const paths = Array.from({ length: STRANDS }, (_, i) => {
    // Fixed waves rather than random ones, so the picture never changes on reload.
    const start = 8 + (i * 104) / (STRANDS - 1);
    const drift = (k) => start + Math.sin(i * 2.4 + k * 1.7) * 17;
    const lined = 14 + (i * 92) / (STRANDS - 1);
    const entry = `M0 ${drift(0)} C60 ${drift(1)} 90 ${drift(2)} 150 ${drift(2)} S250 ${drift(3)} 290 ${(drift(3) + lined) / 2} S360 ${lined} 400 ${lined}`;
    if (i >= accepted) {
      const fall = HEIGHT - 6 - (STRANDS - 1 - i) * Math.min(2.4, 60 / rejected);
      return svg('path', { d: `${entry} C500 ${lined} 500 ${fall} 620 ${fall} L1000 ${fall}`, stroke: `url(#${id}-rejected)` });
    }
    const packed = 32 + (i * 56) / Math.max(1, accepted - 1);
    return svg('path', { d: `${entry} L620 ${lined} C690 ${lined} 690 ${packed} 760 ${packed} L1000 ${packed}`, stroke: `url(#${id}-accepted)` });
  });

  return svg('svg', { class: 'stream-art', viewBox: `0 0 1000 ${HEIGHT}`, preserveAspectRatio: 'none', 'aria-hidden': 'true' }, [
    svg('defs', {}, [
      gradient(`${id}-accepted`, [[0, raw], [0.3, raw], [0.42, valid], [0.66, valid], [0.78, done]]),
      gradient(`${id}-rejected`, [[0, raw], [0.3, raw], [0.46, '#e2657e']]),
    ]),
    ...paths,
  ]);
}

/** stages: three of { label, value, detail }, for uploaded, accepted and ready. */
export function rowStream({ id, stages, rejected, ...art }) {
  return el('div', { class: 'stream' }, [
    el('ul', { class: 'stream-stages' }, stages.map((stage) => el('li', {}, [
      el('span', { class: 'stream-label', text: stage.label }),
      el('strong', { class: 'stream-value', text: stage.value }),
      el('span', { class: 'stream-detail', text: stage.detail }),
    ]))),
    streamArt({ id, ...art }),
    rejected ? el('p', { class: 'stream-rejected', text: rejected }) : null,
  ]);
}
