// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: truncated output with unbalanced braces.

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
  brush.circle(300, 300, 120, 0.3);
