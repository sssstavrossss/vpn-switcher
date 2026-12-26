// The three numbers a city is judged by, and the four steps each one is
// shown in: 0 is the worst and 3 is the best. An unknown number is null.

export const METRICS = {
  load: {
    name: "How busy",
    worst: "Full",
    best: "Quiet",
    level: ({ load }) => (load === null ? null : load < 50 ? 3 : load < 75 ? 2 : load < 90 ? 1 : 0),
    score: ({ load }) => (load === null ? -Infinity : -load),
  },
  free: {
    name: "Free speed",
    worst: "Slow",
    best: "Fast",
    level: ({ free }) => (free === null ? null : free >= 10 ? 3 : free >= 3 ? 2 : free >= 0.5 ? 1 : 0),
    score: ({ free }) => (free === null ? -Infinity : free),
  },
  room: {
    name: "With room",
    worst: "None",
    best: "Most",
    level: ({ room, servers }) => (room === null ? null : room >= servers * 0.75 ? 3 : room >= servers / 3 ? 2 : room > 0 ? 1 : 0),
    score: ({ room, servers }) => (room === null ? -Infinity : room / servers),
  },
};

// The numbers of a whole country. A city with more servers counts for more.
export function combined(cities) {
  const counted = cities.filter((city) => city.room !== null);
  return {
    load: average(cities, "load"),
    free: average(cities, "free"),
    room: counted.length ? total(counted, "room") : null,
    servers: total(counted, "servers"),
  };
}

function average(cities, name) {
  const known = cities.filter((city) => city[name] !== null);
  if (!known.length) {
    return null;
  }
  return known.reduce((sum, city) => sum + city[name] * city.servers, 0) / total(known, "servers");
}

function total(cities, name) {
  return cities.reduce((sum, city) => sum + city[name], 0);
}
