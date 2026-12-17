const fs = await import("node:fs/promises");
const path = await import("node:path");
const { createHash, randomUUID } = await import("node:crypto");

function absolute(value, label) {
  if (typeof value !== "string" || !path.isAbsolute(value)) throw new Error(label + " must be an absolute path");
  return value;
}

function webUrl(value) {
  const url = new URL(value);
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) {
    throw new Error("Expected an HTTP(S) URL without credentials");
  }
  return url;
}

async function loadConfig() {
  const filename = typeof __JOBFLOW_CONFIG_PATH__ !== "undefined"
    ? __JOBFLOW_CONFIG_PATH__ : globalThis.__JOBFLOW_CONFIG_PATH__;
  return JSON.parse(await fs.readFile(absolute(filename, "Config path"), "utf8"));
}

function sleep(minMs, maxMs = minMs) {
  const ms = minMs + Math.floor(Math.random() * (maxMs - minMs + 1));
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function withTimeout(promise, ms, label) {
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(label + " timed out after " + ms + "ms")), ms);
  });
  return Promise.race([promise, deadline]).finally(() => clearTimeout(timer));
}

const taskSpaces = () => withTimeout(listTaskSpaces(), 10000, "listTaskSpaces");
const finishTask = (task, options) => withTimeout(task.finish(options), 10000, "task.finish");
const evaluatePage = (page, ...args) => withTimeout(page.evaluate(...args), 15000, "page.evaluate");
const clickPage = (page, ...args) => withTimeout(page.click(...args), 15000, "page.click");
const fillPage = (page, ...args) => withTimeout(page.fill(...args), 15000, "page.fill");

async function getWorkPage(task) {
  const blank = (await task.tabs()).find((tab) =>
    tab.label && tab.openedBy !== "unknown" && (!tab.url || tab.url === "about:blank"));
  return blank ? task.page(blank.label) : task.newPage();
}

class BrowserPause extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function detectRiskOrAuth(page, siteRules = {}) {
  return evaluatePage(page, (rules) => {
    const visible = (el) => el.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
    const any = (selector) => [...document.querySelectorAll(selector)].some(visible);
    const url = location.hostname + location.pathname;
    const body = (document.body?.innerText || "").trim();
    const heading = [...document.querySelectorAll("h1,h2,[role=alert],[role=dialog],.modal,.dialog,.semi-modal,.ant-modal,.arco-modal,.el-dialog")]
      .filter(visible).map((el) => el.innerText || "").join("\n");
    const prominent = document.title + "\n" + heading + "\n" + (body.length < 550 ? body : "");
    const risk = /安全验证|人机验证|滑动验证|请完成验证|拖动滑块|访问过于频繁|操作过于频繁|访问异常|风险验证|请求被拦截|访问受限|captcha|verify you are human|unusual traffic|access denied|too many requests/i;
    const auth = /登录后(?:查看|继续|投递)|请先登录|扫码登录|二维码登录|手机号登录|(?:手机|短信)验证码登录|(?:sign|log) in to (?:continue|apply)/i;
    const matches = (pattern, value) => pattern && new RegExp(pattern, "i").test(value);
    if (/\/(?:captcha|verify-slider|security-check|website-login\/error)(?:[./]|$)/i.test(url) ||
        any('iframe[src*="captcha" i],iframe[src*="challenge" i],iframe[src*="verify-slider"],#verify-slider,.verify-slider,.geetest_panel,.nc_wrapper,.captcha-dialog,#captcha') ||
        risk.test(prominent) || matches(rules.riskUrl, url) || matches(rules.riskText, prominent)) {
      return { blocked: true, status: "paused_risk", reason: "Browser displayed a verification or risk-control challenge" };
    }
    const otp = any('input[autocomplete="one-time-code"],input[name="otp" i],input[placeholder*="短信验证码"],input[placeholder*="手机验证码"],input[placeholder*="verification code" i]') ||
      any('input[type="tel"],input[autocomplete="tel"],input[placeholder*="手机"],input[name="phone" i],input[name="mobile" i]') &&
      (any('input[placeholder*="验证码"]') ||
        [...document.querySelectorAll('button,[role=button],a')].some((el) => visible(el) &&
          /^(?:获取|发送|重新获取)(?:短信)?验证码$/.test(el.innerText?.trim())));
    if (/^(?:login|passport|sso|auth)\.|\/(?:login|sign[-_]?in|sso|oauth2?|authorize|user\/login|web\/user)(?:[./]|$)/i.test(url) ||
        /#\/?(?:login|sign[-_]?in|sso)(?:[/?]|$)/i.test(location.hash) || otp ||
        any('input[type=password],.login-container,.login-modal,.login-dialog,.login-popup,img[alt*="扫码登录"],img[alt*="登录二维码"]') ||
        auth.test(prominent) || matches(rules.authUrl, url) || matches(rules.authText, prominent) ||
        (/(^|\.)zhipin\.com$/.test(location.hostname) && (
          any('a[ka="header-login"],.header-login-btn,.btn-sign-switch') ||
          [...document.querySelectorAll("header a,.nav-figure a,.user-nav a")].some(
            (el) => visible(el) && /^(登录\/注册|登录)$/.test(el.innerText.trim())) ||
          /登录查看完整内容/.test(body.slice(0, 4000))
        ))) {
      return { blocked: true, status: "auth_expired", reason: "Browser displayed a sign-in wall" };
    }
    return { blocked: false };
  }, siteRules);
}

async function checkPage(page, siteRules) {
  const state = await detectRiskOrAuth(page, siteRules);
  if (state.blocked) {
    const error = new BrowserPause(state.status, state.reason);
    error.page = page;
    throw error;
  }
}

async function checkAfterError(page, error, siteRules) {
  if (error instanceof BrowserPause) {
    error.page ||= page;
    throw error;
  }
  await checkPage(page, siteRules).catch((blocked) => {
    if (blocked instanceof BrowserPause) throw blocked;
  });
}

async function navigate(page, url, { timeout = 25000, siteRules } = {}) {
  const target = webUrl(url).href;
  try {
    const receipt = await page.goto(target, { waitUntil: "domcontentloaded", timeout });
    if (receipt?.dialog) throw new BrowserPause("paused_risk", "Browser displayed an unexpected dialog");
  } catch (error) {
    await checkAfterError(page, error, siteRules);
    if (!/timeout|timed out/i.test(error.code + " " + error.message)) throw error;
    // A slow page may already have committed. Never reuse an unrelated stale DOM.
    if (await page.url() !== target) throw error;
    await page.waitForLoadState("domcontentloaded", { timeout: 4000 });
  }
  await checkPage(page, siteRules);
}

async function clickObserved(page, selector, label, siteRules) {
  const receipt = await clickPage(page, selector, { label });
  if (receipt?.dialog) {
    const error = new BrowserPause("paused_risk", "Browser displayed an unexpected dialog");
    error.page = page;
    throw error;
  }
  await checkPage(page, siteRules);
  return receipt;
}

async function handOffToUser(task, page, reason, config = {}) {
  if (config.unattended === true) return false;
  if (typeof page?.cdp === "function") await page.cdp("Page.bringToFront", {}).catch(() => {});
  if (typeof task.handOff === "function") await task.handOff(reason);
  return true;
}

async function writeCheckpoint(checkpointPath, payload) {
  if (!checkpointPath) return;
  const filename = absolute(checkpointPath, "Result path");
  await fs.mkdir(path.dirname(filename), { recursive: true });
  const temp = filename + "." + randomUUID() + ".tmp";
  try {
    await fs.writeFile(temp, JSON.stringify(payload) + "\n", { mode: 0o600, flag: "wx" });
    await fs.rename(temp, filename);
  } finally {
    await fs.rm(temp, { force: true });
  }
}

async function finishRun(defaultSpace, result, work, { isolated = false } = {}) {
  let config;
  let task;
  let finishing = false;
  try {
    config = await loadConfig();
    absolute(config.output_path, "output_path");
    const name = isolated ? defaultSpace + "-" + randomUUID() : config.task_name || defaultSpace;
    const entry = isolated ? undefined : (await taskSpaces()).find((space) => space.name === name);
    if (entry?.ownership === "agentDelegatedToUser" &&
        (config.resume_handed_off !== true || config.unattended === true)) {
      throw new BrowserPause("auth_expired", "Task space is with the user; hand it back before rerunning");
    }
    task = !entry ? await createTaskSpace(name)
      : entry.ownership === "agentDelegatedToUser" ? await takeOverTaskSpace(name)
      : entry.ownership === "user" ? await claimTaskSpace(name) : await useTaskSpace(name);
    const workPage = await work(config, task);
    const keep = new Set(result.kept_pages || []);
    if (workPage?.keepOpen && workPage.page?.label) keep.add(workPage.page.label);
    if (!workPage?.handedOff) {
      finishing = true;
      await finishTask(task, { keep: [...keep] });
    }
  } catch (error) {
    if (error instanceof BrowserPause) {
      result.status = error.status;
      result.stop_reason = error.message;
      if ("needs_login" in result) result.needs_login = error.status === "auth_expired";
      if (task) {
        if (config.unattended === true) {
          if (typeof error.page?.close === "function") {
            await withTimeout(Promise.resolve().then(() => error.page.close()), 10000, "page.close").catch(() => {});
          }
          const keep = (result.kept_pages || []).filter((label) => label !== error.page?.label);
          if (result.kept_pages) result.kept_pages = keep;
          await finishTask(task, { keep }).catch((failure) => { result.error = failure.message; });
        } else {
          try { await handOffToUser(task, error.page, error.message, config); }
          catch { result.error = "Browser handoff failed"; }
        }
      }
    } else {
      result.status = "failed";
      result.error = error.message || String(error);
      if (task && !finishing) await finishTask(task, { keep: result.kept_pages || [] }).catch(() => {});
    }
  }

  if (config) {
    try {
      await writeCheckpoint(config._checkpoint_path, result);
      await writeCheckpoint(config.output_path, result);
    } catch {
      result.status = "failed";
      result.error = "Could not write run result";
    }
  }
  console.log("__JOBFLOW_RESULT__:" + JSON.stringify(result));
}

function normalizedCardText(value) {
  return String(value ?? "").normalize("NFKC").trim().toLowerCase();
}

function shouldSkipCard(card, filters) {
  const known = filters.knownIdsSet || filters.knownIds;
  if (known?.has(String(card.id))) return { skip: true, reason: "known_id" };
  const company = normalizedCardText(card.company ?? card.company_name);
  const title = normalizedCardText(card.title ?? card.job_title);
  const matches = (value, needles = []) => needles.some((needle) => {
    const text = normalizedCardText(needle);
    return text && value.includes(text);
  });
  if (matches(company, filters.blockedCompanies)) return { skip: true, reason: "blocked_company" };
  if (matches(title, filters.excludedTitleKeywords)) return { skip: true, reason: "excluded_title" };
  if (filters.noisePatterns?.some((pattern) => pattern instanceof RegExp
    ? new RegExp(pattern.source, pattern.flags.replace(/[gy]/g, "")).test(title)
    : matches(title, [pattern]))) return { skip: true, reason: "noise_title" };
  return { skip: false, reason: "" };
}

function collectorFilters(config, ids = config.known_external_ids) {
  return {
    knownIdsSet: new Set((ids || []).map(String)),
    blockedCompanies: config.blocked_companies || config.blockedCompanies,
    excludedTitleKeywords: config.excluded_title_keywords || config.excludedTitleKeywords,
    noisePatterns: config.noise_patterns,
  };
}

function rotatedQueries(config, queries, result) {
  const total = queries.length;
  const start = Number.isSafeInteger(config.start_query_index) ? config.start_query_index : 0;
  result.next_query_idx = total ? ((start % total) + total) % total : 0;
  const cap = Number.isSafeInteger(config.max_queries) ? config.max_queries : config.quick === true ? 4 : total;
  return Array.from({ length: Math.max(0, Math.min(cap, total)) }, (_, offset) => {
    const index = (result.next_query_idx + offset) % total;
    return { ...queries[index], nextIndex: (index + 1) % total };
  });
}

function collectorKnownKeys(config) {
  const keys = new Set((config.known_keys || []).map((key) => String(key).trim()));
  const canonical = (value) => {
    try {
      const url = new URL(value);
      const job = url.searchParams.get("encryptJobId");
      return url.origin + url.pathname.replace(/\/$/, "") + (job ? "?encryptJobId=" + job : "");
    } catch { return value; }
  };
  const urls = new Set();
  for (const key of keys) {
    if (!/^https?:/i.test(key)) continue;
    urls.add(canonical(key));
    try {
      const url = new URL(key);
      const id = url.pathname.match(/^\/(?:job_detail|intern|explore|discovery\/item|search_result)\/([\w-]+)(?:\.html)?\/?$/)?.[1] ||
        url.searchParams.get("encryptJobId");
      if (id) keys.add(id);
    } catch { /* preserve the original key */ }
  }
  return (card) => keys.has(String(card.id)) || keys.has(card.url) || urls.has(canonical(card.url));
}

function quickDetailCap(config, queries, cap) {
  if (config.quick !== true || !Number.isFinite(config.max_details_budget)) return cap;
  return Math.min(cap, Math.max(1, Math.floor(config.max_details_budget / (queries + 1))));
}

function takeBudget(config, result, unit) {
  const counter = unit + "_checked";
  if (result[counter] >= (config["max_" + unit + "_budget"] ?? Infinity)) {
    result.status = "partial";
    result.stop_reason = "max_" + unit + "_budget";
    return false;
  }
  result[counter]++;
  return true;
}

function sha256Hex(bufOrStr) {
  return createHash("sha256").update(bufOrStr).digest("hex");
}

function cleanMultilineText(text) {
  return String(text ?? "").replace(/\r\n?/g, "\n").replace(/[^\S\n]+$/gm, "")
    .trim().replace(/\n{4,}/g, "\n\n\n");
}

async function clickListControl(page, pattern, label, next = false) {
  const selector = await evaluatePage(page, ({ pattern, next }) => {
    const match = new RegExp(pattern, "i");
    const control = [...document.querySelectorAll('a,button,[role=button],[role=tab],.sort-item,.filter-item,.filter-btn,.filter-button,.filter-panel li,.filters li,.sort-list li, label')]
      .find((el) => el.getClientRects().length && !el.disabled &&
        !el.matches(".disabled,.is-disabled,[aria-disabled=true]") &&
        ((next && el.matches("[rel=next],.btn-next")) ||
          match.test((el.getAttribute("aria-label") || el.innerText || "").trim())));
    if (!control) return "";
    const parts = [];
    for (let el = control; el !== document.body; el = el.parentElement) {
      parts.unshift(el.localName + ":nth-child(" + ([...el.parentElement.children].indexOf(el) + 1) + ")");
    }
    return "body > " + parts.join(" > ");
  }, { pattern, next });
  if (!selector) return false;
  await clickObserved(page, selector, label);
  return true;
}

async function scrollList(page, panels) {
  await evaluatePage(page, (selectors) => {
    const scroller = [...document.querySelectorAll(selectors)].find((node) =>
      node.scrollHeight > node.clientHeight + 50 && /auto|scroll/.test(getComputedStyle(node).overflowY));
    (scroller || document.scrollingElement)?.scrollBy(0, Math.max(500, innerHeight * 0.85));
  }, panels);
}

const atsHosts = [
  "feishu.cn", "mokahr.com", "myworkdayjobs.com", "greenhouse.io", "lever.co", "ashbyhq.com",
  "beisen.com", "zhiye.com", "hotjob.cn", "wintalent.cn", "bytedance.com", "jobs.qq.com",
  "talent.baidu.com", "campus.163.com", "zhaopin.com",
];

function allowedPortalUrl(original, current) {
  if (original.origin === current.origin &&
      (current.protocol === "https:" || ["localhost", "127.0.0.1", "[::1]"].includes(current.hostname))) return true;
  if (current.protocol !== "https:") return false;
  if (atsHosts.some((host) => current.hostname === host || current.hostname.endsWith("." + host))) return true;
  const root = (host) => {
    const labels = host.split(".");
    if (labels.length < 2 || host.includes(":") || /^\d+(?:\.\d+)+$/.test(host)) return host;
    const suffixSize = labels.at(-1).length === 2 &&
      /^(?:ac|co|com|edu|gov|net|org|or|ne|go|ge|mil|nom)$/.test(labels.at(-2)) ? 2 : 1;
    return labels.slice(-suffixSize - 1).join(".");
  };
  return root(original.hostname) === root(current.hostname) &&
    !["github.io", "appspot.com", "vercel.app", "netlify.app", "cloudfront.net", "pages.dev"].includes(root(current.hostname));
}

async function checkPortalTarget(page, original) {
  await checkPage(page);
  if (original && !allowedPortalUrl(original, webUrl(await page.url()))) {
    throw new Error("Portal redirected outside the company or supported HTTPS ATS hosts");
  }
}

function portalControls() {
  const visible = (node) => node.getClientRects().length && getComputedStyle(node).visibility !== "hidden";
  const text = (node) => (node.getAttribute("aria-label") || node.innerText || node.value || "").trim();
  const selector = (node) => {
    if (!node) return "";
    const parts = [];
    for (; node && node !== document.body; node = node.parentElement) {
      parts.unshift(node.localName + ":nth-child(" + ([...node.parentElement.children].indexOf(node) + 1) + ")");
    }
    return "body > " + parts.join(" > ");
  };
  const dialog = '[role=dialog],.modal,.dialog,.ant-modal,.arco-modal,.el-dialog';
  const finalConfirmation = /确认(?:提交|投递|申请)|(?:提交|投递)后.{0,16}(?:不可|无法)|submit (?:your |this )?application/i;
  const controls = [...document.querySelectorAll("button,a,[role=button],input[type=button]")].filter((node) =>
    visible(node) && !node.disabled && node.getAttribute("aria-disabled") !== "true" &&
    !(node.type === "submit" && node.form));
  const dismiss = controls.find((node) => {
    const overlay = node.closest(dialog + ",[id*=cookie i],[class*=cookie i],.guide-modal,.driver-popover,.introjs-tooltip");
    return overlay && !finalConfirmation.test(overlay.innerText || "") &&
      /cookie|新手引导|操作引导|应用指引|引导提示|使用指引|tour|walkthrough/i.test(
      [overlay.innerText, overlay.className, overlay.id].join(" ")) &&
      /^(?:拒绝全部|仅(?:使用|接受)?必要(?:的)?(?:\s*cookie)?|关闭|知道了|跳过|稍后|好的|close|dismiss|reject all|essential only|got it|skip|×|✕)$/i.test(text(node));
  });
  const apply = controls.filter((node) => /^(?:投递简历|立即申请|立即投递|申请职位|apply(?: now| for this job)?)$/i.test(text(node)));
  const applyHref = apply.length === 1 ? apply[0].closest("a[href]")?.href || "" : "";
  const route = location.pathname + location.hash;
  const applicationRoute = /\/(?:apply|application(?:-form)?)(?:[/?#]|$)/i;
  const detail = !applicationRoute.test(route) && (/\/(?:detail|job-detail|position-detail)(?:[/?#]|$)/i.test(route) ||
    Boolean(document.querySelector('[itemtype$="JobPosting"],[data-job-detail],.job-detail,.position-detail')) ||
    (/^https?:/i.test(applyHref) && applicationRoute.test(new URL(applyHref).pathname + new URL(applyHref).hash)));
  const upload = controls.some((node) => /^(?:上传简历|选择简历|上传我的简历|upload (?:a |your )?(?:resume|cv)|choose (?:resume|cv))$/i.test(text(node)));
  const hasForm = upload || Boolean(document.querySelector('input[type="file"]:not([disabled])')) ||
    [...document.querySelectorAll('input:not([type=hidden]),textarea,select,[role=combobox]')].some((node) =>
      visible(node) && !node.disabled && !node.closest("header,nav,[role=search]") &&
      !/^(?:button|submit|reset|search|radio|checkbox|image)$/.test(node.type || "") &&
      (node.closest("form,.form-item,.ant-form-item,.arco-form-item,.el-form-item") ||
        /姓名|电话|手机|邮箱|学校|first.?name|last.?name|email|phone/i.test(
          [node.name, node.placeholder, node.getAttribute("aria-label")].join(" "))));
  const parse = controls.filter((node) => {
    const prompt = node.closest(dialog)?.innerText || "";
    return !finalConfirmation.test(prompt) &&
      (/^(?:解析并覆盖|一键解析(?:简历)?|确认覆盖|确认解析|覆盖现有信息)$/i.test(text(node)) ||
        /^(?:确认|确定|继续|覆盖|confirm|continue|overwrite)$/i.test(text(node)) &&
        /(?:简历.{0,30}(?:解析|覆盖)|(?:解析|覆盖).{0,30}简历|parse.{0,25}resume|overwrite.{0,25}(?:resume|profile))/i.test(prompt));
  });
  const parseControl = parse.find((node) => node.closest(dialog)) || parse[0];
  return { hasForm, dismiss: selector(dismiss), apply: detail && apply.length === 1 ? selector(apply[0]) : "",
    applyHref: /^https?:/i.test(applyHref) ? applyHref : "", parse: selector(parseControl),
    parseLabel: parseControl ? text(parseControl) : "" };
}

async function waitForPortalForm(task, initialPage, original) {
  let page = initialPage;
  let followed = false;
  let dismissed = 0;
  const deadline = Date.now() + 8000;
  do {
    await checkPortalTarget(page, original);
    const controls = await evaluatePage(page, portalControls);
    if (controls.dismiss && dismissed < 2) {
      dismissed++;
      await clickObserved(page, controls.dismiss, "Dismiss portal guide or cookie notice");
    } else if (controls.hasForm) {
      return page;
    } else if (!followed && controls.apply) {
      if (original && controls.applyHref && !allowedPortalUrl(original, webUrl(controls.applyHref))) {
        throw new Error("Application link leads outside the company or supported HTTPS ATS hosts");
      }
      followed = true;
      const receipt = await clickObserved(page, controls.apply, "Open application form");
      if (receipt?.popups?.length > 1) throw new Error("Portal opened more than one application page");
      if (receipt?.popups?.length === 1) page = task.page(receipt.popups[0].label);
    }
    await sleep(250);
  } while (Date.now() < deadline);
  await checkPortalTarget(page, original);
  return page;
}

async function prefillPortalPhone(page, phone, target) {
  if (!phone || !target || !allowedPortalUrl(webUrl(target), webUrl(await page.url()))) return;
  if ((await detectRiskOrAuth(page)).status !== "auth_expired") return;
  const selector = await evaluatePage(page, () => {
    const usable = [...document.querySelectorAll('input[type=tel],input[autocomplete=tel],input[placeholder*="手机号"],input[name="phone" i],input[name="mobile" i]')]
      .filter((node) => node.getClientRects().length && getComputedStyle(node).visibility !== "hidden" &&
        !node.disabled && !node.readOnly && !node.value.trim());
    if (usable.length !== 1) return "";
    const parts = [];
    for (let node = usable[0]; node !== document.body; node = node.parentElement) {
      parts.unshift(node.localName + ":nth-child(" + ([...node.parentElement.children].indexOf(node) + 1) + ")");
    }
    return "body > " + parts.join(" > ");
  });
  if (selector) await fillPage(page, selector, String(phone));
}

function readForm() {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const text = (node) => clean(node?.innerText || node?.textContent);
  const byIds = (ids) => clean((ids || "").split(/\s+/)
    .map((id) => text(document.getElementById(id))).join(" "));
  const selectorFor = (node) => {
    if (node.id) {
      const selector = "#" + CSS.escape(node.id);
      if (document.querySelectorAll(selector).length === 1) return selector;
    }
    const parts = [];
    for (let current = node; current && current !== document.body; current = current.parentElement) {
      parts.unshift(current.localName + ":nth-child(" + ([...current.parentElement.children].indexOf(current) + 1) + ")");
    }
    return "body > " + parts.join(" > ");
  };
  const widgets = '[role=combobox],.arco-select,.ant-select,.el-select,.beisen-select,.bs-select';
  const fields = [...document.querySelectorAll('input,textarea,select,[role=radio],[role=checkbox],' + widgets)]
    .filter((node) => !node.parentElement?.closest(widgets) || node.matches('input[type=file]'));
  return fields.map((node, index) => {
    const tag = node.localName;
    const role = node.getAttribute("role") || "";
    const type = tag === "select" ? tag : node.matches(widgets) ? "combobox" : tag === "input" ? node.type : role || tag;
    const fieldset = node.closest("fieldset,[role=radiogroup],[role=group]");
    const wrapper = node.closest(".form-item,.el-form-item,.ant-form-item,.arco-form-item,.beisen-form-item,.bs-form-item,.field,.question");
    const groupLabel = byIds(fieldset?.getAttribute("aria-labelledby")) ||
      clean(fieldset?.getAttribute("aria-label")) || text(fieldset?.querySelector("legend"));
    const ownLabel = byIds(node.getAttribute("aria-labelledby")) || clean(node.getAttribute("aria-label")) ||
      clean([...(node.labels || [])].map(text).join(" ")) || text(node.closest("label"));
    const wrapperLabel = text(wrapper?.querySelector("label,.label,.question-title,.arco-form-item-label"));
    const choice = ["radio", "checkbox"].includes(type);
    const label = clean((choice && groupLabel) || ownLabel || groupLabel || wrapperLabel ||
      node.placeholder || node.getAttribute("data-label") || node.name || node.id).replace(/^\*+\s*|\s*\*+$/g, "");
    const accessibleOption = byIds(node.getAttribute("aria-controls") || node.getAttribute("aria-owns"));
    const optionRoot = document.getElementById(node.getAttribute("aria-controls")) ||
      document.getElementById(node.getAttribute("aria-owns")) || node;
    const options = tag === "select" ? [...node.options].map((option) => text(option)) :
      [...optionRoot.querySelectorAll("[role=option]")].map(text).filter(Boolean);
    if (choice) {
      const peers = type === "radio" && node.name ? fields.filter((item) =>
        item.type === "radio" && item.name === node.name && item.form === node.form) : [];
      if (peers.length) {
        options.push(...peers.map((item) => clean([...(item.labels || [])].map(text).join(" ")) || item.value));
      } else {
        options.push(ownLabel || node.value || text(node));
      }
    }
    if (!options.length && type === "combobox" && accessibleOption && optionRoot.matches("[role=option]")) {
      options.push(accessibleOption);
    }
    const context = groupLabel || text(wrapper?.parentElement?.querySelector(":scope > h2,:scope > h3"));
    const identity = [label, node.name, node.id].join(" ");
    const category = type === "file" ? "file" :
      /内推|推荐[码人]|referral|referrer/i.test(identity) ? "referral" :
      /学校|院校|学历|学位|专业|毕业|教育|入学|school|university|degree|major|graduat|education/i.test(identity + " " + context) ? "education" :
      /实习经历|项目经历|工作经历|任职|工作单位|雇主|employer|employment history|work experience/i.test(identity + " " + context) ? "experience" :
      /姓.?名|手机|电话|邮箱|电子邮件|证件|性别|出生|所在城市|作品集|portfolio|e-?mail|phone|mobile|first.?name|last.?name|full.?name|^name(?:\s|$)/i.test(identity) ? "basic" :
      type === "textarea" || /自我介绍|请(?:描述|说明|简述|填写)|为什么|motivation|tell us|describe|why\b/i.test(identity) ? "open_question" : "other";
    const required = Boolean(node.required || node.getAttribute("aria-required") === "true" ||
      fieldset?.getAttribute("aria-required") === "true" ||
      wrapper?.matches(".is-required,.required") ||
      wrapper?.querySelector(".ant-form-item-required") ||
      /(^|\s)\*|\*$/.test(ownLabel || wrapperLabel));
    const checked = node.checked || node.getAttribute("aria-checked") === "true";
    const selected = type === "combobox" && node.querySelector(
      ".arco-select-view-value,.ant-select-selection-item,.el-select__selected-item:not(.is-transparent),.beisen-select-value,.bs-select-value,[aria-selected=true]");
    const comboText = type === "combobox" && !node.querySelector('[role=option],input') ? text(node) : "";
    const displayed = clean(text(selected) || node.getAttribute("aria-valuetext") || node.value ||
      node.querySelector("input")?.value || comboText);
    const current = type === "file" || (["combobox", "select"].includes(type) &&
      (!node.value && tag === "select" || /^(?:请选择.*|选择|please select.*|select(?: an option)?|choose(?: an option)?)[.…]*$/i.test(displayed)))
      ? "" : displayed;
    const nativeChoice = choice && tag !== "input" ? node.querySelector('input[type="' + type + '"]') : null;
    return {
      id: "f" + (index + 1), label, type, required, options: [...new Set(options.filter(Boolean))],
      placeholder: node.getAttribute("placeholder") || node.getAttribute("aria-placeholder") || "",
      max_length: Number.isInteger(node.maxLength) && node.maxLength >= 0 ? node.maxLength : null,
      selector_hint: selectorFor(node), category, name: node.name || "", dom_id: node.id || "",
      accept: node.accept || "", has_file: Boolean(node.files?.length),
      visible: Boolean((node.getClientRects().length || choice && node.closest("label")?.getClientRects().length) &&
        getComputedStyle(node.closest("label") || node).visibility !== "hidden"),
      writable: !node.disabled && !node.readOnly && node.getAttribute("aria-disabled") !== "true",
      current, checked: Boolean(checked), option_label: ownLabel || text(node),
      group_label: groupLabel || wrapperLabel,
      choice_context: choice ? clean([label, ownLabel, text(node.closest("label")), text(wrapper),
        text(node.parentElement)].join(" ")).slice(0, 1200) : "",
      option_value: node.value || node.getAttribute("data-value") || "",
      group_key: type === "radio" || role === "radio"
        ? (node.name ? (node.form ? selectorFor(node.form) : "") + ":" + node.name
          : fieldset ? selectorFor(fieldset) : nativeChoice?.name || "") : "",
    };
  });
}
