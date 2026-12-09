// node shots_help.js <lang> <outdir>: the eight Help screenshots, seen by a band leader (900001). Run through run.sh.
const { chromium } = require("playwright");
const crypto = require("crypto");
const [lang, outDir] = process.argv.slice(2);
const token = "123456:TEST-TOKEN";
const fields = { auth_date: String(Math.floor(Date.now() / 1000)), user: JSON.stringify({ id: 900001, first_name: "Demo", username: "aruzhan_s", language_code: lang }) };
const check = Object.keys(fields).sort().map((k) => `${k}=${fields[k]}`).join("\n");
const secret = crypto.createHmac("sha256", "WebAppData").update(token).digest();
const initData = new URLSearchParams({ ...fields, hash: crypto.createHmac("sha256", secret).update(check).digest("hex") }).toString();

const toRow = `(() => { const wrap = document.querySelector(".grid-wrap"); const cell = [...document.querySelectorAll("td.time")].find((td) => td.textContent === "14:00");
  wrap.scrollTop = cell.parentElement.offsetTop - document.querySelector(".schedule thead, .schedule tr").offsetHeight; })()`;
const today = "document.querySelector('th.today').dataset.date";
const pick = (from) => `document.querySelector('td[data-date="' + ${today} + '"][data-from="${from}"]').click()`;
const scenes = {
  book: ["#/schedule", `${toRow}; window.scrollTo(0, document.body.scrollHeight); ${pick(990)}; ${pick(1050)};`],
  limit: ["#/schedule", `${toRow}; ${pick(990)}; ${pick(1080)}; document.querySelectorAll("#selbar button")[1].click();`],
  // the morning is empty: leave it out so the strip above the grid and the afternoon fit on one screen
  mine: ["#/schedule", `[...document.querySelectorAll("td.time")].filter((td) => td.textContent < "14:00").forEach((td) => td.parentElement.remove()); window.scrollTo(0, 0);`],
  contact: ["#/schedule", `${toRow}; [...document.querySelectorAll(".event")].find((e) => !e.classList.contains("mine") && !e.classList.contains("staff")).click();`],
  bands: ["#/bands", `document.querySelector("a.band-row").click();`],
  concerts: ["#/concerts", `document.querySelector("a.concert-link").click();`],
  history: ["#/concerts/history", ``],
  notify: ["#/me", `const h = [...document.querySelectorAll("#app h2")].find((x) => x.closest(".card") && x.closest(".card").querySelector(".notify-row.master")); window.scrollTo(0, h.closest(".card").getBoundingClientRect().top + window.scrollY - 64);`],
};
(async () => {
  const browser = await chromium.launch();
  const errors = [];
  for (const [key, [hash, js]] of Object.entries(scenes)) {
    const page = await browser.newPage({ viewport: { width: 375, height: 812 }, deviceScaleFactor: 2 });
    page.on("pageerror", (e) => errors.push(`${key}: ${e}`));
    page.on("console", (m) => { if (m.type() === "error") errors.push(`${key}: ${m.text()}`); });
    await page.route("https://telegram.org/**", (route) => route.fulfill({ contentType: "text/javascript", body:
      `window.Telegram={WebApp:{initData:${JSON.stringify(initData)},initDataUnsafe:{user:{id:900001,language_code:"${lang}"}},ready(){},expand(){},openTelegramLink(){},openLink(){},HapticFeedback:{notificationOccurred(){},impactOccurred(){}}}};` }));
    await page.goto(`http://127.0.0.1:8012/webapp/schedule${hash}`);
    await page.waitForTimeout(1500);
    if (js) { await page.evaluate(js); await page.waitForTimeout(1300); }
    await page.screenshot({ path: `${outDir}/${key}.png` });
    await page.close();
  }
  console.log(errors.length ? "ERRORS:\n" + errors.join("\n") : "no errors");
  await browser.close();
})();
