// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: rejected for writing a text label on canvas.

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
  brush.fill("#d97e68", 185);
  brush.circle(300, 300, 110, 0.3);
  text("watercolour flower", 210, 305);
}
