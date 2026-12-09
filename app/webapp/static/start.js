"use strict";

function navIcon(route) {
  const paths = {
    schedule: "M3 6h18v15H3z M7 3v6 M17 3v6 M3 11h18 M7 15h3 M14 15h3",
    concerts: "M3 4h18v16 M3 4v16 M9 4c0 7-2 11-6 12 M15 4c0 7 2 11 6 12 M9 20h6",
    bands: "M16 21v-2a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4v2 M20 21v-2a4 4 0 0 0-3-4 M13 8a3 3 0 1 1-6 0 3 3 0 0 1 6 0 M16 5a3 3 0 0 1 0 6",
    me: "M20 21v-2a5 5 0 0 0-5-5H9a5 5 0 0 0-5 5v2 M16 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0",
    admin: "M4 6h7 M15 6h5 M4 12h3 M11 12h9 M4 18h11 M19 18h1 M11 4v4 M7 10v4 M15 16v4",
  };
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(namespace, "path");
  path.setAttribute("d", paths[route]);
  svg.append(path);
  return svg;
}

main();
