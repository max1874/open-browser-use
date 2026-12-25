// Draws the icon: node docs/icon/draw.mjs writes light.svg, dark.svg (the tile)
// and small.svg (16 and 32 pixels: no tile, no glow) beside this file. The PNGs
// in extension/icons are these, rendered.
import { writeFileSync } from "node:fs";

const arrow = (s) => `M0 0L${0.47 * s} ${s}Q${0.18 * s} ${0.76 * s} 0 ${0.76 * s}Q${-0.18 * s} ${0.76 * s} ${-0.47 * s} ${s}Z`;
// Another session's pointer, behind the first: the arrow's lower edge once more.
const wake = (s, gap, k = 0.92) => {
  const x = 0.47 * s * k, top = 0.76 * s + gap, end = s + gap - (1 - k) * 0.24 * s;
  return `M${x} ${end}Q${0.38 * x} ${top} 0 ${top}Q${-0.38 * x} ${top} ${-x} ${end}`;
};
const radial = (id, cy, r, stops) =>
  `<radialGradient id="${id}" gradientUnits="userSpaceOnUse" cx="0" cy="${cy}" r="${r}">${stops
    .map(([at, color]) => `<stop offset="${at}" stop-color="${color}"/>`).join("")}</radialGradient>`;

const BLUE = {
  light: [[0.4, "#a9d4ff"], [0.62, "#5aa9ff"], [0.82, "#2f7dff"], [1, "#1b3fdc"]],
  dark: [[0.4, "#ffffff"], [0.55, "#cfe6ff"], [0.72, "#6fb4ff"], [0.88, "#3b8bff"], [1, "#2a55f0"]],
  small: [[0.4, "#7cbcff"], [0.7, "#3b8bff"], [1, "#2a55f0"]],
};
const CORAL = [[0.5, "#ffc7ac"], [0.9, "#ff7d57"]];

function draw(name, { at, s, edge, gap, band, ground, glow }) {
  const place = `transform="translate(${at} ${at}) rotate(-45)"`;
  const body = (paint, more = "") =>
    `<path d="${arrow(s)}" ${place} fill="${paint}" stroke="${paint}" stroke-width="${edge}" stroke-linejoin="round"${more}/>`;
  writeFileSync(new URL(`${name}.svg`, import.meta.url), `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024">
<defs>${radial("blue", 1.75 * s, 1.85 * s, BLUE[name])}${radial("coral", 1.9 * s + gap, 1.25 * s, CORAL)}<filter id="blur" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="40"/></filter></defs>
${ground ? `<rect width="1024" height="1024" fill="${ground}"/>` : ""}${glow ? body("#2f7dff", ` filter="url(#blur)" opacity="${glow}"`) : ""}
<path d="${wake(s, gap)}" ${place} fill="none" stroke="url(#coral)" stroke-width="${band}" stroke-linecap="round"/>
${body("url(#blue)")}
</svg>
`);
}

const tile = { at: 196, s: 550, edge: 72, gap: 148, band: 72 };
draw("light", { ...tile, ground: "#fbfaf8", glow: 0.35 });
draw("dark", { ...tile, ground: "#131218", glow: 0.5 });
draw("small", { at: 88, s: 684, edge: 94, gap: 202, band: 116 });
