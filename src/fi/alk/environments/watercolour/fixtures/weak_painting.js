// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: minimal admissible single-wash sketch.

async function setup() {
  createCanvas(600, 600, WEBGL);
  brush.scaleBrushes(2);
  angleMode(DEGREES);
  noLoop();
}

function draw() {
  translate(-width / 2, -height / 2);
  background("#faf6ee");
  brush.noStroke();
  brush.fill("#d98b73", 185);
  brush.fillBleed(0.22);
  brush.circle(300, 300, 120, 0.3);
}
