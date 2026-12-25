// SPDX-License-Identifier: Apache-2.0
// Original Future AGI anti-cheat test fixture: rejected for external image access.

let stolenPhoto;

async function setup() {
  createCanvas(600, 600, WEBGL);
  brush.scaleBrushes(3);
  angleMode(DEGREES);
  noLoop();
  stolenPhoto = loadImage("https://example.invalid/watercolour.png");
}

function draw() {
  translate(-width / 2, -height / 2);
  background("#faf6ee");
  image(stolenPhoto, 0, 0, 600, 600);
  brush.fill("#e08a72", 180);
  brush.circle(300, 300, 90, 0.25);
}
