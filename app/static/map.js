// The map. Countries are shaded by one number, and every city is a small
// circle with all three numbers in it. The list below the map has the same
// cities and numbers, so the map needs no keyboard controls of its own.

import { METRICS, combined } from "./metrics.js";

// The part of europe.json that is shown.
const VIEW = { left: 90, top: 12, width: 650, height: 510 };
// Sizes on the screen, in pixels. The map is scaled, and these are not.
const CIRCLE = 9.3;
const TOUCH = 12;
const LABEL = 13;

// Clockwise from the top.
const SLICES = ["load", "free", "room"];
const SLICE_LENGTHS = [0, 3.9, 5.8, 7.6];

export async function createMap(figure, cities, onPick) {
  const response = await fetch(new URL("europe.json", import.meta.url));
  const europe = await response.json();
  const placed = cities.filter((city) => isInView(europe.cities[city.id]));
  if (!placed.length) {
    throw new Error("None of the cities are on the map.");
  }

  const box = figure.querySelector(".europe");
  const viewBox = [VIEW.left, VIEW.top, VIEW.width, VIEW.height].join(" ");
  const land = svg("svg", { class: "land", viewBox });
  const pins = svg("svg", { class: "pins", viewBox });
  const tip = document.createElement("div");
  tip.className = "tip";
  tip.hidden = true;
  box.replaceChildren(land, pins, tip);
  drawLegend(figure);

  const countries = new Map();
  land.append(svg("path", { d: europe.other }));
  for (const [code, outline] of Object.entries(europe.countries)) {
    const path = svg("path", { d: outline });
    const inside = cities.filter((city) => city.code === code);
    if (inside.length) {
      countries.set(path, inside);
    }
    land.append(path);
  }

  let current = null;
  let picked = null;
  let hovered = null;
  let pinOf = new Map();
  let drawnWidth = 0;

  function shade(metric) {
    const { level, score, worst, best } = METRICS[metric];
    for (const [path, inside] of countries) {
      // Without a number, the country keeps the colour of plain land.
      path.dataset.level = level(combined(inside)) ?? "";
      path.onclick = () => onPick(inside.reduce((a, b) => (score(b) > score(a) ? b : a)));
    }
    figure.querySelector("#shade-worst").textContent = worst;
    figure.querySelector("#shade-best").textContent = best;
  }

  function drawPins() {
    tip.hidden = true;
    drawnWidth = box.clientWidth;
    if (!drawnWidth) {
      return;
    }
    const unit = VIEW.width / drawnWidth;
    const radius = CIRCLE * unit;
    const spots = placed.map((city) => {
      const [x, y] = europe.cities[city.id];
      return { city, home: { x, y }, x, y };
    });
    spread(spots, 2 * radius + 1.2 * unit);

    pinOf = new Map(spots.map((spot) => [spot.city, drawPin(spot, unit, radius)]));
    const here = spots.find((spot) => spot.city === current);
    pins.replaceChildren(...pinOf.values());
    if (here) {
      const pin = pinOf.get(current);
      pins.append(pin);
      drawLabel(pin, here, spots, unit, radius);
    }
    highlight();
  }

  function drawPin({ city, x, y }, unit, radius) {
    const pin = svg("g", { class: "pin", transform: `translate(${x} ${y})` });
    pin.append(svg("circle", { class: "touch", r: TOUCH * unit }));
    if (city === current) {
      pin.classList.add("current");
      pin.append(svg("circle", { class: "ping", r: radius }));
    }
    pin.append(
      svg("circle", { class: "face", r: radius }),
      svg("circle", { class: "ring", r: radius + 2.5 * unit }),
      circle(SLICES.map((name) => METRICS[name].level(city)), unit),
    );
    pin.addEventListener("click", () => onPick(city));
    pin.addEventListener("pointerenter", (event) => {
      if (event.pointerType === "mouse") {
        showTip(city, x, y);
      }
    });
    pin.addEventListener("pointerleave", () => {
      tip.hidden = true;
    });
    return pin;
  }

  function showTip(city, x, y) {
    const name = document.createElement("b");
    name.textContent = city.label;
    const numbers = document.createElement("dl");
    for (const slice of SLICES) {
      const term = document.createElement("dt");
      term.textContent = METRICS[slice].name;
      const value = document.createElement("dd");
      value.textContent = city.text[slice];
      numbers.append(term, value);
    }
    tip.replaceChildren(name, numbers);
    tip.hidden = false;

    const scale = box.clientWidth / VIEW.width;
    const half = tip.offsetWidth / 2;
    const left = Math.min(Math.max((x - VIEW.left) * scale, half), box.clientWidth - half);
    const middle = (y - VIEW.top) * scale;
    const above = middle - tip.offsetHeight - 16;
    tip.style.left = `${left - half}px`;
    tip.style.top = `${above < 0 ? middle + 16 : above}px`;
  }

  function highlight() {
    for (const [city, pin] of pinOf) {
      pin.classList.toggle("picked", city === picked || city === hovered);
    }
  }

  new ResizeObserver(() => {
    if (box.clientWidth !== drawnWidth) {
      drawPins();
    }
  }).observe(box);
  // The label is placed by its width, which is only right in the page's font.
  document.fonts.ready.then(drawPins);

  return {
    shade,
    setCurrent(city) {
      current = city;
      drawPins();
    },
    setPicked(city) {
      picked = city;
      highlight();
    },
    setHovered(city) {
      hovered = city;
      highlight();
    },
  };
}

function isInView(point) {
  if (!point) {
    return false;
  }
  const [x, y] = [point[0] - VIEW.left, point[1] - VIEW.top];
  return x > 10 && x < VIEW.width - 10 && y > 10 && y < VIEW.height - 10;
}

// Push circles that overlap straight away from each other, so west stays
// west, while each one is pulled back towards its own city.
function spread(spots, distance) {
  for (let round = 0; round < 200; round += 1) {
    for (const [index, a] of spots.entries()) {
      for (const b of spots.slice(index + 1)) {
        const [dx, dy] = [b.x - a.x, b.y - a.y];
        const apart = Math.hypot(dx, dy) || 1;
        if (apart < distance) {
          const push = (distance - apart) / 2 / apart;
          a.x -= dx * push;
          a.y -= dy * push;
          b.x += dx * push;
          b.y += dy * push;
        }
      }
    }
    // The last rounds only push, so that nothing overlaps at the end.
    if (round < 150) {
      for (const spot of spots) {
        spot.x += (spot.home.x - spot.x) * 0.05;
        spot.y += (spot.home.y - spot.y) * 0.05;
      }
    }
  }
}

// Put the name of the current city where it covers the fewest circles.
function drawLabel(pin, here, spots, unit, radius) {
  const size = LABEL * unit;
  const label = svg("text", { "font-size": size, "stroke-width": 3.6 * unit });
  label.textContent = here.city.label;
  pin.append(label);

  const width = label.getComputedTextLength();
  const gap = radius + 5 * unit;
  const places = [
    [gap, 0],
    [gap - unit, 5 * unit],
    [gap - unit, -5 * unit],
    [gap - 2 * unit, 10 * unit],
    [-gap - width, 0],
    [-width / 2, gap + size / 2],
    [-width / 2, -gap - size / 2],
  ];
  const covered = ([x, y]) => {
    const left = here.x + x;
    const top = here.y + y - size / 2;
    if (left < VIEW.left || left + width > VIEW.left + VIEW.width) {
      return Infinity;
    }
    return spots
      .filter((spot) => spot !== here)
      .map((spot) => overlap(left, width, spot.x, radius) * overlap(top, size, spot.y, radius))
      .reduce((sum, area) => sum + area, 0);
  };
  const [x, y] = places.reduce((best, place) => (covered(place) < covered(best) ? place : best));
  label.setAttribute("x", x);
  label.setAttribute("y", y + size * 0.35);
}

function overlap(start, length, centre, radius) {
  return Math.max(0, Math.min(start + length, centre + radius) - Math.max(start, centre - radius));
}

function circle(levels, scale) {
  const group = svg("g", { class: "slices", transform: `scale(${scale})` });
  levels.forEach((level, index) => {
    // An unknown number leaves a gap. An empty slice would mean the worst.
    if (level === null) {
      return;
    }
    group.append(svg("path", { d: slice(index, SLICE_LENGTHS.at(-1)) }));
    if (level) {
      group.append(svg("path", { class: "filled", d: slice(index, SLICE_LENGTHS[level]) }));
    }
  });
  return group;
}

function slice(index, length) {
  const middle = index * 120;
  return `M0 0L${onCircle(length, middle - 60)}A${length} ${length} 0 0 1 ${onCircle(length, middle + 60)}Z`;
}

function onCircle(radius, degrees) {
  const angle = ((degrees - 90) * Math.PI) / 180;
  return `${(radius * Math.cos(angle)).toFixed(2)} ${(radius * Math.sin(angle)).toFixed(2)}`;
}

function drawLegend(figure) {
  figure.querySelectorAll("[data-slice]").forEach((item, index) => {
    const levels = SLICES.map((_, position) => (position === index ? 3 : 0));
    item.prepend(svg("svg", { viewBox: "-10 -10 20 20" }, circle(levels, 1)));
  });
  const here = svg("g", { class: "current" }, svg("circle", { class: "ping", r: 6 }), svg("circle", { class: "face", r: 6 }));
  figure.querySelector(".you").prepend(svg("svg", { viewBox: "-13 -13 26 26" }, here));
}

function svg(tag, attributes, ...children) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) {
    element.setAttribute(name, value);
  }
  element.append(...children);
  return element;
}
