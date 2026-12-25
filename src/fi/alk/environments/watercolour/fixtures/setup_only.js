// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: setup-only sketch (draw is optional).

async function setup() {
  createCanvas(600, 600, WEBGL);
  brush.scaleBrushes(3);
  angleMode(DEGREES);
  noLoop();
  translate(-width / 2, -height / 2);
  background("#f7f2e7");
  brush.noStroke();
  brush.fill("#df7f6a", 200);
  brush.fillBleed(0.24);
  brush.circle(300, 300, 160, 0.3);
}
