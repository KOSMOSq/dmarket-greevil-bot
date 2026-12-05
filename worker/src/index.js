/**
 * Telegram webhook for the "Купить" button under DMarket finder messages.
 *
 * Flow: "🛒 Купить $X" -> "✅ Подтвердить / ✖ Отмена" -> DMarket buy -> the
 * button turns into the result and a reply with details is sent.
 * Also answers /start and /balance (or the "💰 Баланс" keyboard button).
 *
 * Secrets (wrangler secret put ...), never in code:
 *   TELEGRAM_BOT_TOKEN, WEBHOOK_SECRET  - Telegram side
 *   OWNER_ID                            - the only Telegram user allowed to buy
 *   DMARKET_PUBLIC_KEY, DMARKET_SECRET_KEY - DMarket trading API key pair (hex)
 * Vars (wrangler.toml): MAX_PRICE_CENTS - hard cap for a single purchase.
 */
const DMARKET_API = "https://api.dmarket.com";

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "POST") return new Response("ok");
    // Telegram echoes the secret we registered with setWebhook; anything else is forged.
    if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) {
      return new Response("forbidden", { status: 403 });
    }
    const update = await request.json();
    if (update.callback_query) ctx.waitUntil(handleCallback(update.callback_query, env));
    if (update.message) ctx.waitUntil(handleMessage(update.message, env));
    return new Response("ok");
  },
};

const BALANCE_BUTTON = "💰 Баланс";

async function handleMessage(message, env) {
  const chatId = message.chat.id;
  if (String(message.from?.id) !== String(env.OWNER_ID)) {
    return send(env, chatId, "Это личный бот.");
  }
  const text = (message.text || "").trim();
  if (text === "/balance" || text === BALANCE_BUTTON) {
    return send(env, chatId, await balanceText(env), balanceKeyboard());
  }
  if (text === "/start") {
    return send(env, chatId,
      "Присылаю новые находки с DMarket с кнопкой «Купить».\n" +
      `Баланс — кнопка «${BALANCE_BUTTON}» внизу или /balance.`, balanceKeyboard());
  }
}

function balanceKeyboard() {
  return { keyboard: [[{ text: BALANCE_BUTTON }]], resize_keyboard: true, is_persistent: true };
}

async function handleCallback(query, env) {
  const [action, offerId, priceCents] = (query.data || "").split(":");
  const chatId = query.message?.chat.id;
  const messageId = query.message?.message_id;

  if (String(query.from.id) !== String(env.OWNER_ID)) {
    return answer(env, query.id, "Покупать может только владелец бота", true);
  }
  if (action === "bal") return answer(env, query.id, await balanceText(env), true);
  if (!offerId || !/^\d+$/.test(priceCents || "")) return answer(env, query.id);
  const price = `$${(Number(priceCents) / 100).toFixed(2)}`;

  if (action === "b") {
    if (!(await offerStillListed(offerId))) {
      await answer(env, query.id, "Лот уже продан", true);
      return setButtons(env, chatId, messageId, [noopButton("❌ Уже продан")]);
    }
    await answer(env, query.id);
    return setButtons(env, chatId, messageId, [
      { text: `✅ Подтвердить ${price}`, callback_data: `c:${offerId}:${priceCents}` },
      { text: "✖ Отмена", callback_data: `x:${offerId}:${priceCents}` },
    ]);
  }

  if (action === "x") {
    await answer(env, query.id, "Отменено");
    return setButtons(env, chatId, messageId, [buyButton(offerId, priceCents)]);
  }

  if (action !== "c") return answer(env, query.id);

  if (Number(priceCents) > Number(env.MAX_PRICE_CENTS)) {
    const limit = `$${(Number(env.MAX_PRICE_CENTS) / 100).toFixed(2)}`;
    await answer(env, query.id, `Дороже лимита ${limit} — купи вручную на DMarket`, true);
    return setButtons(env, chatId, messageId, [buyButton(offerId, priceCents)]);
  }

  // Swap the buttons first so a second tap can't send a second order.
  await answer(env, query.id, "Покупаю…");
  await setButtons(env, chatId, messageId, [noopButton("⏳ Покупаю…")]);

  const result = await buyOffer(env, offerId, priceCents).catch((error) => ({
    ok: false, reason: `ошибка запроса: ${error.message}`,
  }));

  if (result.ok && result.status === "TxSuccess") {
    await setButtons(env, chatId, messageId, [noopButton(`✅ Куплено за ${price}`)]);
    return reply(env, chatId, messageId, `✅ Куплено за ${price}. Предмет в инвентаре DMarket.`);
  }
  if (result.ok && result.status === "TxPending") {
    // DMarket has no buyer-side status endpoint; if the offer left the market
    // a few seconds later, our pending order is what took it.
    await sleep(8000);
    const gone = !(await offerStillListed(offerId));
    const label = gone ? `✅ Похоже, куплено за ${price}` : "⏳ Покупка в обработке";
    await setButtons(env, chatId, messageId, [noopButton(label)]);
    return reply(env, chatId, messageId,
      gone ? `✅ Заказ принят, лот снят с продажи. Проверь инвентарь DMarket.`
           : `⏳ DMarket ещё обрабатывает заказ (${result.orderId || "без id"}). Проверь инвентарь через минуту.`);
  }

  // DMarket doesn't document a "sold" code, so check the market ourselves.
  if (!(await offerStillListed(offerId))) {
    await setButtons(env, chatId, messageId, [noopButton("❌ Не успел — уже продан")]);
    return reply(env, chatId, messageId, "❌ Не успел: лот купили раньше. Деньги не списаны.");
  }
  await setButtons(env, chatId, messageId, [buyButton(offerId, priceCents, "🔁 Ещё раз")]);
  return reply(env, chatId, messageId, `❌ Не куплено: ${result.reason || result.status}`);
}

// ---------- DMarket ----------

async function buyOffer(env, offerId, priceCents) {
  const body = JSON.stringify({
    offers: [{ offerId, price: { amount: String(priceCents), currency: "USD" }, type: "dmarket" }],
  });
  const response = await dmarketRequest(env, "PATCH", "/exchange/v1/offers-buy", body);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    return { ok: false, reason: explainError(data.code || data.error, data.message || response.status) };
  }
  const failCode = data.dmOffersFailReason?.code;
  if (data.status === "TxFailed" || failCode) {
    return { ok: false, status: data.status, reason: explainError(failCode, data.status) };
  }
  return { ok: true, status: data.status, orderId: data.orderId };
}

// Read-only signed request: shows the keys and signature work without buying.
async function balanceText(env) {
  try {
    const response = await dmarketRequest(env, "GET", "/account/v1/balance");
    const data = await response.json().catch(() => ({}));
    if (!response.ok) return `❌ DMarket: ${explainError(data.code || data.error, data.message || response.status)}`;
    const balance = `💰 Баланс DMarket: $${(Number(data.usd) / 100).toFixed(2)}`;
    // The account id lets the finder skip your own listings (DMARKET_OWNER_ID on GitHub).
    const user = await (await dmarketRequest(env, "GET", "/account/v1/user")).json().catch(() => ({}));
    return user.id ? `${balance}\nID аккаунта: ${user.id}` : balance;
  } catch (error) {
    return `❌ Ошибка запроса: ${error.message}`;
  }
}

async function dmarketRequest(env, method, path, body = "") {
  const timestamp = String(Math.floor(Date.now() / 1000));
  // DMarket signs METHOD + path(+query) + body + timestamp with Ed25519.
  const message = new TextEncoder().encode(method + path + body + timestamp);
  const key = await signingKey(env.DMARKET_SECRET_KEY);
  const signature = toHex(new Uint8Array(await crypto.subtle.sign("Ed25519", key, message)));
  return fetch(DMARKET_API + path, {
    method,
    body: body || undefined,
    headers: {
      ...(body ? { "Content-Type": "application/json" } : {}),
      "X-Api-Key": env.DMARKET_PUBLIC_KEY.toLowerCase(),
      "X-Sign-Date": timestamp,
      "X-Request-Sign": `dmar ed25519 ${signature}`,
    },
  });
}

// DMarket's secret key is a NaCl Ed25519 key in hex: a 32-byte seed, or the
// 64-byte seed+public key. WebCrypto imports the seed wrapped in PKCS#8.
const PKCS8_ED25519_PREFIX = fromHex("302e020100300506032b657004220420");

function signingKey(hex) {
  const seed = fromHex(hex.trim()).slice(0, 32);
  const pkcs8 = new Uint8Array([...PKCS8_ED25519_PREFIX, ...seed]);
  return crypto.subtle.importKey("pkcs8", pkcs8, { name: "Ed25519" }, false, ["sign"]);
}

// A sold or delisted offer comes back as 200 with an empty list. Any other
// answer means we can't tell, so treat the offer as still listed.
async function offerStillListed(offerId) {
  const response = await fetch(`${DMARKET_API}/exchange/v1/offers/v2/${offerId}?gameId=9a92`);
  if (!response.ok) return true;
  const data = await response.json().catch(() => ({}));
  return (data.offers || []).length > 0;
}

function explainError(code, fallback) {
  const known = {
    BalanceInsufficientFunds: "не хватает баланса",
    NotEnoughBalance: "не хватает баланса",
    InsufficientFunds: "не хватает баланса",
    InvalidAPIKey: "неверный API-ключ DMarket",
    InvalidSignature: "неверная подпись (проверь секретный ключ)",
    APIKeyDisabled: "API-ключ DMarket отключён",
  };
  return known[code] || `${code || "ошибка"} (${fallback})`;
}

// ---------- Telegram ----------

function buyButton(offerId, priceCents, text) {
  const price = `$${(Number(priceCents) / 100).toFixed(2)}`;
  return { text: text || `🛒 Купить ${price}`, callback_data: `b:${offerId}:${priceCents}` };
}

function noopButton(text) {
  return { text, callback_data: "n" };
}

function telegram(env, method, payload) {
  return fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

function answer(env, callbackQueryId, text, showAlert = false) {
  return telegram(env, "answerCallbackQuery",
    { callback_query_id: callbackQueryId, text, show_alert: showAlert });
}

function setButtons(env, chatId, messageId, buttons) {
  return telegram(env, "editMessageReplyMarkup",
    { chat_id: chatId, message_id: messageId, reply_markup: { inline_keyboard: [buttons] } });
}

function send(env, chatId, text, replyMarkup) {
  return telegram(env, "sendMessage", { chat_id: chatId, text, reply_markup: replyMarkup });
}

function reply(env, chatId, messageId, text) {
  return telegram(env, "sendMessage",
    { chat_id: chatId, text, reply_parameters: { message_id: messageId } });
}

// ---------- helpers ----------

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function toHex(bytes) {
  return [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function fromHex(hex) {
  return Uint8Array.from(hex.match(/../g).map((h) => parseInt(h, 16)));
}
