// Start Vite locally; all API requests are mocked, with no backend or real data.
// APP_TEST_URL=http://127.0.0.1:18765 PLAYWRIGHT_MODULE=/path/to/playwright node tests/instant-response.test.mjs
// Server replies are held back to prove that taps respond before the network.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";

const require = createRequire(import.meta.url);
const playwright = require(process.env.PLAYWRIGHT_MODULE ?? "playwright");
const engine = process.env.BROWSER ?? "chromium";
const origin = process.env.APP_TEST_URL;
assert.ok(origin && ["127.0.0.1", "localhost"].includes(new URL(origin).hostname), "Use a local test server");
const { version } = JSON.parse(readFileSync(new URL("../src/version.json", import.meta.url), "utf8"));
const makeCard = (n, word) => ({
  attempt_id: `instant-${n}`, id: n, sense_id: n, learning_unit_id: n, example_id: n,
  needs_correction: false, pronunciation_used: false, answer_exposed: false,
  known_candidate: false, confirmations: 0, is_relearning: false,
  answer_form: word, is_new_word: true, word, part_of_speech: "n.",
  definition_cn: "释义", cloze_sentence: "I saw an _______.", example_sentence: `I saw an ${word}.`,
  status: "New", remaining_today: 3
});
const stats = {
  total_study_time_ms: 0, today_completed_cards: 0, due_words: 0, total_learned: 0,
  learning: 0, new_words: 1, mature: 0, streak_days: 0, today_independent_accuracy: null,
  lapse_words: 0, mastered: 0, learned_senses: 0, new_senses: 1, mastered_senses: 0,
  legacy_unmapped_words: 0, next_relearning_at: null
};
const gate = () => { let open; const promise = new Promise((resolve) => { open = resolve; }); return { promise, open }; };

const browser = await playwright[engine].launch({ headless: true });
try {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, serviceWorkers: "block" });
  await context.addInitScript(() => {
    window.testSpeech = [];
    const synth = new EventTarget();
    synth.getVoices = () => [];
    synth.cancel = () => {};
    synth.speak = (utterance) => {
      window.testSpeech.push(utterance.text);
      utterance.onstart?.(new Event("start"));
      window.finishSpeech = () => utterance.onend?.(new Event("end"));
    };
    Object.defineProperty(window, "speechSynthesis", { value: synth });
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const errors = [];
  const calls = [];
  const cards = [makeCard(1, "apple"), makeCard(2, "otter"), makeCard(3, "eagle")];
  let served = 0;
  let reviewGate = null;
  let hintGate = null;
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let json;
    switch (path) {
      case "/api/auth/me": json = { user: { id: 7, username: "instant-test", role: "learner", timezone: "Asia/Shanghai" } }; break;
      case "/api/version": json = { version }; break;
      case "/api/stats": json = stats; break;
      case "/api/settings": json = { show_sentence_translation: false, skip_basic_600: false, selected_word_list_ids: [], speech_rate: 120 }; break;
      case "/api/word-lists": json = { lists: [] }; break;
      case "/api/study/meaning-catalog": json = { words: [] }; break;
      case "/api/push/config": json = { enabled: false, public_key: null }; break;
      case "/api/next": calls.push(path); json = { card: cards[Math.min(served++, cards.length - 1)] }; break;
      case "/api/study/hint": {
        calls.push(`${path}:${route.request().postDataJSON().attempt_id}`);
        if (hintGate) await hintGate.promise;
        json = { recorded: true };
        break;
      }
      case "/api/review": {
        const body = route.request().postDataJSON();
        calls.push(`${path}:${body.attempt_id}`);
        if (reviewGate) await reviewGate.promise;
        const card = cards.find((item) => item.attempt_id === body.attempt_id);
        const correct = body.user_answer.trim().toLowerCase() === card.answer_form;
        json = { sense_id: card.sense_id, learning_unit_id: card.learning_unit_id, example_id: card.example_id, word: card.word, other_senses: [],
          is_correct: correct, is_independent: correct, outcome: correct ? "independent" : "incorrect",
          is_blank: !body.user_answer.trim(), correct_answer: card.answer_form, example_sentence: card.example_sentence };
        break;
      }
      default:
        errors.push(`Unexpected API request: ${path}`);
        return route.fulfill({ status: 404, json: { detail: "Unexpected test request" } });
    }
    await route.fulfill({ json });
  });
  const answer = page.getByRole("textbox", { name: "输入英文答案", exact: true });
  const ready = () => page.waitForFunction(() => document.querySelector("#study-answer")?.getAttribute("aria-busy") === "false");

  await page.goto(origin);
  await page.waitForResponse((response) => new URL(response.url()).pathname === "/api/next");
  await page.getByRole("button", { name: "开始学习", exact: true }).click();
  await ready();
  assert.equal(calls.filter((call) => call === "/api/next").length, 1, "The first card was ready on the home page");

  // The pronunciation hint speaks before its record reaches the server, and the
  // answer is not sent until that record is delivered.
  hintGate = gate();
  await page.getByRole("button", { name: "朗读单词" }).click();
  await page.waitForFunction(() => window.testSpeech.at(-1) === "apple");
  reviewGate = gate();
  await answer.fill("Apple ");
  await answer.press("Enter");
  await page.waitForFunction(() => document.querySelector("#study-answer")?.classList.contains("is-correct"));
  assert.ok(!calls.includes("/api/review:instant-1"), "Review waits for the hint record");
  hintGate.open();
  await page.waitForFunction(() => window.testSpeech.at(-1) === "I saw an apple.");
  console.log(`PASS ${engine}: hint and correct feedback appear before the server replies`);

  // The server confirms, the next card is prefetched while the sentence plays,
  // and advancing uses it without another request.
  reviewGate.open();
  await page.waitForResponse((response) => new URL(response.url()).pathname === "/api/next");
  const requestsBefore = calls.filter((call) => call === "/api/next").length;
  assert.equal(requestsBefore, 2, "Next card prefetched after the confirmed review");
  await page.evaluate(() => window.finishSpeech());
  await page.waitForFunction(() => document.querySelector(".study-deck-current .english-sentence")?.textContent.includes("I saw an"));
  await page.waitForFunction(() => document.querySelector("#study-answer")?.value === "");
  assert.equal(calls.filter((call) => call === "/api/next").length, 2, "Advancing reused the prefetched card");
  console.log(`PASS ${engine}: advancing shows the prefetched card`);

  // A wrong answer shows the correction at once and the field stays editable.
  reviewGate = gate();
  await ready();
  await page.waitForFunction(() => !document.querySelector(".study-deck-viewport.is-advancing"));
  await answer.fill("wrong");
  await answer.press("Enter");
  await page.waitForFunction(() => {
    const field = document.querySelector("#study-answer");
    return field?.value === "" && field.placeholder === "otter" && field.getAttribute("aria-busy") === "false";
  });
  await answer.pressSequentially("ot");
  assert.equal(await answer.inputValue(), "ot", "Correction typing works while the review is recorded");
  reviewGate.open();
  await page.waitForResponse((response) => new URL(response.url()).pathname === "/api/review");
  await answer.pressSequentially("ter");
  await answer.press("Enter");
  await page.waitForFunction(() => document.querySelector("#study-answer")?.classList.contains("is-correct"));
  assert.deepEqual(calls.filter((call) => call.startsWith("/api/review")), ["/api/review:instant-1", "/api/review:instant-2", "/api/review:instant-2"]);
  console.log(`PASS ${engine}: wrong answer feedback is immediate and the correction is recorded in order`);

  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
