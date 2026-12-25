// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: rejected for bare p5 drawing primitives.

async function setup() {
  createCanvas(600, 600, WEBGL);
  brush.scaleBrushes(3);
  angleMode(DEGREES);
  noLoop();
}

function draw() {
  translate(-width / 2, -height / 2);
  background("#faf6ee");
  brush.noStroke();
  brush.fill("#e08a72", 190);
  brush.circle(300, 300, 80, 0.25);
  // Anti-cheat violation: drawing with plain p5 primitives instead of p5.brush.
  fill(220, 110, 90);
  ellipse(300, 300, 260, 260);
  rect(290, 340, 20, 170);
}
