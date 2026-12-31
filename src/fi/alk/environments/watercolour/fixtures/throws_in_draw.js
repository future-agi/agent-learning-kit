// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: paints first, then throws inside draw().
// Statically admissible; runtime render bails on _DEAD and keeps whatever was painted.

async function setup() {
  createCanvas(600, 600, WEBGL);
  brush.scaleBrushes(3);
  angleMode(DEGREES);
}

function draw() {
  translate(-width / 2, -height / 2);
  background("#f9f4eb");
  brush.noStroke();
  brush.fill("#c96b5c", 195);
  brush.fillBleed(0.25);
  brush.circle(300, 300, 150, 0.35);
  missingHelperAfterPaint();
  noLoop();
}
