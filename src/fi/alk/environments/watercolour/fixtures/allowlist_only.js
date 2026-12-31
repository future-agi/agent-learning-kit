// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: strictly uses the 10-method string-free allowlist.

async function setup() {
  createCanvas(600, 600, WEBGL);
  brush.scaleBrushes(3);
  angleMode(DEGREES);
  noLoop();
}

function draw() {
  translate(-width / 2, -height / 2);
  background("#fbf7ef");

  brush.noStroke();
  brush.fill("#e29278", 190);
  brush.fillBleed(0.25);
  brush.fillTexture(0.4, 0.35);

  brush.beginShape(0.75);
  brush.vertex(220, 210);
  brush.vertex(380, 200);
  brush.vertex(410, 355);
  brush.vertex(235, 375);
  brush.endShape(true);

  brush.fill("#a83b46", 215);
  brush.circle(300, 290, 62, 0.35);
  brush.noFill();
}
