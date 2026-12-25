// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: rejected for omitting WEBGL in createCanvas.

async function setup() {
  createCanvas(600, 600);
  brush.scaleBrushes(3);
  angleMode(DEGREES);
  noLoop();
}

function draw() {
  background("#faf6ee");
  brush.noStroke();
  brush.fill("#d98b73", 185);
  brush.circle(300, 300, 120, 0.3);
}
