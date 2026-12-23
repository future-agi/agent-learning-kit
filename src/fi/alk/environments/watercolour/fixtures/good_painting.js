// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: admissible multi-wash watercolour painting.
// Note: mentions words like point (300, 300) and curve (outer lobe) inside comments
// to confirm comment stripping prevents false bare_primitives rejections.

async function setup() {
  createCanvas(600, 600, WEBGL);
  brush.scaleBrushes(3);
  angleMode(DEGREES);
  noLoop();
}

function drawPetalLobe(cx, cy, angleDeg, radius, spreadDeg, colorHex, opacity) {
  brush.noStroke();
  brush.fill(colorHex, opacity);
  brush.fillBleed(0.24);
  brush.fillTexture(0.45, 0.3);
  brush.beginShape(0.8);
  const steps = 8;
  for (let i = 0; i < steps; i++) {
    const theta = angleDeg - spreadDeg + (2 * spreadDeg * i) / (steps - 1);
    const radialScale = i === 0 || i === steps - 1 ? 0.35 : 0.85 + 0.15 * Math.sin((i / steps) * Math.PI);
    const px = cx + Math.cos((theta * Math.PI) / 180) * radius * radialScale;
    const py = cy + Math.sin((theta * Math.PI) / 180) * radius * radialScale;
    brush.vertex(px, py);
  }
  brush.vertex(cx, cy);
  brush.endShape(true);
}

function draw() {
  translate(-width / 2, -height / 2);
  background("#f8f3e8");

  // Warm cream underwash near the center point (300, 300)
  brush.noStroke();
  brush.fill("#f2d5bd", 155);
  brush.fillBleed(0.28);
  brush.circle(300, 290, 145, 0.35);

  // Soft sage foliage beneath the blossom
  drawPetalLobe(300, 320, 128, 225, 22, "#6b8b63", 175);
  drawPetalLobe(300, 320, 52, 210, 20, "#7c9b6f", 165);

  // Tapered painted stem using filled vertices
  brush.fill("#587451", 195);
  brush.fillBleed(0.18);
  brush.beginShape(0.2);
  brush.vertex(294, 330);
  brush.vertex(306, 330);
  brush.vertex(316, 525);
  brush.vertex(302, 528);
  brush.endShape(true);

  // Five layered coral petals (outer glaze + richer inner glaze)
  const petalAngles = [-90, -18, 54, 126, 198];
  for (const ang of petalAngles) {
    drawPetalLobe(300, 285, ang, 215, 34, "#e6856e", 185);
    drawPetalLobe(300, 285, ang + 4, 155, 26, "#d45a4f", 205);
  }

  // Deep crimson heart and golden pollen accents
  brush.fill("#8f2433", 220);
  brush.fillBleed(0.22);
  brush.circle(300, 285, 36, 0.4);
  brush.fill("#e8ba4a", 215);
  brush.circle(304, 278, 12, 0.3);
  brush.noFill();
}
