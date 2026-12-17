function readBoss() {
  const visible = (el) => el.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
  const text = (el) => (el?.innerText || el?.value || el?.getAttribute("aria-label") || "").trim();
  const selector = (el) => {
    if (!el) return "";
    const parts = [];
    for (; el !== document.body; el = el.parentElement) {
      parts.unshift(el.localName + ":nth-child(" + ([...el.parentElement.children].indexOf(el) + 1) + ")");
    }
    return "body > " + parts.join(" > ");
  };
  const actions = [...document.querySelectorAll('button,a,[role=button],.btn-startchat,.btn-send')].filter(visible);
  const buttons = actions.filter((el) => /^(立即沟通|继续沟通)$/.test(text(el)));
  const cta = buttons.length === 1 ? buttons[0] : null;
  const textAreas = [...document.querySelectorAll(
    '#chat-input,.chat-input textarea,.chat-input [contenteditable=true],.chat-editor textarea,' +
    '.chat-editor [contenteditable=true],.message-editor textarea,.message-editor [contenteditable=true],' +
    '.chat-conversation textarea,.chat-conversation [contenteditable=true],textarea[placeholder*="消息"],' +
    '[contenteditable=true][data-placeholder*="消息"],[contenteditable=true][role=textbox]'
  )].filter((el) => visible(el) && !el.disabled && !el.readOnly &&
    (el.matches("input,textarea") || el.isContentEditable));
  const editor = textAreas.length === 1 ? textAreas[0] : null;
  const chat = editor?.closest(".chat-conversation,.chat-dialog,.chat-container,.chat-detail,.modal,[role=dialog]");
  const send = actions.filter((el) => /^(发送|send)$/i.test(text(el)) && !el.disabled &&
    !el.matches("[aria-disabled=true],.disabled") && (!chat || chat.contains(el)));
  const history = [...document.querySelectorAll(
    '.message-list .message-item,.chat-message-list .message-item,.chat-message-list .message,' +
    '.chat-conversation .message-item,.chat-history .message-item,.message-list .item-myself,' +
    '.message-list .item-friend,.message-list .message-content,.chat-conversation .message-content'
  )].filter((el) => visible(el) && text(el) && !el.closest(".system-message,.message-system"));
  const outgoing = [...document.querySelectorAll(
    '.item-myself .text,.item-myself .message-content,.message-item.is-self .message-content,' +
    '.message-item.self .message-content,.message-item.mine .message-content,[data-direction=outgoing] .message-content,' +
    '.message-item[data-direction=outgoing]'
  )].filter(visible).map(text).filter(Boolean);
  const failureText = /发送失败|发送出错|发送异常|发送未成功|消息未送达|点击重发|网络异常|网络错误|failed to send|send(?:ing)? failed|message not delivered|network error/i;
  const sendFailed = [...document.querySelectorAll(
    '[role=alert],[role=status],.toast,.toast-error,.message-notice,.chat-tips,.message-list [title],' +
    '.item-myself .error,.item-myself .message-error,.item-myself .message-fail,' +
    '.item-myself .icon-fail,.item-myself .re-send,.message-item[data-status=failed],' +
    '.message-item[data-status=error]'
  )].some((el) => visible(el) && (
    failureText.test([text(el), el.title, el.getAttribute("aria-label")].join(" ")) ||
    el.matches('.toast-error,.error,.message-error,.message-fail,.icon-fail,.re-send,[data-status=failed],[data-status=error]')
  ));
  const sendPending = [...document.querySelectorAll(
    '.item-myself .message-loading,.message-item[data-status=sending],.chat-tips,[role=status]'
  )].some((el) => visible(el) && (
    el.matches('.message-loading,[data-status=sending]') || /发送中|sending message/i.test(text(el))
  ));
  const notices = [...document.querySelectorAll(
    '.job-status,.job-banner,.job-detail,.chat-header,.chat-title,.chat-tips,[role=alert],[role=dialog],.modal'
  )].filter(visible).map(text).join("\n");
  const readVisible = (selector) => [...document.querySelectorAll(selector)].filter(visible).map(text).find(Boolean) || "";
  const enabled = (el) => el && !el.disabled && !el.matches("[aria-disabled=true],.disabled,.is-disabled");
  return {
    button: text(cta), buttonSelector: enabled(cta) ? selector(cta) : "",
    continuing: buttons.some((el) => text(el) === "继续沟通"),
    closed: /职位已关闭|职位已下架|职位已停止招聘|该职位已失效|职位已暂停招聘|该职位不存在|已停止招聘|职位已招满|职位已结束|停止招聘|停止招募|已停招|暂停招聘|职位已下线|岗位已关闭|岗位已下架/.test(notices) ||
      actions.some((el) => /^(?:已下架|已关闭|停止招聘|暂停招聘|已?停招|已下线)$/.test(text(el))),
    jobId: document.querySelector(".job-banner[data-encrypt-job-id],.job-detail[data-encrypt-job-id]")?.dataset.encryptJobId,
    preset: /(?:自动|预设|默认)打招呼.{0,16}(?:已开启|开启中|已启用)|(?:已开启|已启用).{0,16}(?:自动|预设|默认)打招呼/.test(notices),
    jobTitle: readVisible(".job-banner h1,.job-detail h1"),
    company: readVisible(".job-boss-info .boss-company,.job-boss-info .company-name,.job-company .company-name,.sider-company a[href*='/gongsi/'],.company-info a[href*='/gongsi/']"),
    editor: selector(editor), draft: editor?.value ?? text(editor), send: send.length === 1 ? selector(send[0]) : "",
    history: history.length,
    outgoing, sendFailed, sendPending,
  };
}

function bossUrl(value) {
  const url = webUrl(value);
  if (url.protocol !== "https:" || !/(^|\.)zhipin\.com$/i.test(url.hostname)) {
    throw new Error("Expected a BOSS 直聘 HTTPS URL");
  }
  return url;
}

function bossJobId(url) {
  return url.pathname.match(/^\/job_detail\/([\w-]+)(?:\.html|\/)?$/)?.[1] || url.searchParams.get("encryptJobId");
}

function matchesExpected(actual, expected) {
  const normalize = (value) => normalizedCardText(value).replace(/[\s\p{P}\p{S}]+/gu, "");
  const live = normalize(actual);
  const target = normalize(expected);
  return Boolean(live && target) && (live.includes(target) || target.includes(live));
}

function seconds(value, min, max) {
  if (!Array.isArray(value) || value.length !== 2 ||
      value.some((item) => !Number.isFinite(item) || item < min || item > max) || value[0] > value[1]) {
    return [min, max];
  }
  return value;
}

async function pacedWait(page, range) {
  const min = Math.ceil(range[0] * 1000);
  const max = Math.floor(range[1] * 1000);
  const delay = min + Math.floor(Math.random() * (max - min + 1));
  const until = Date.now() + delay;
  while (Date.now() < until) {
    await sleep(Math.min(1500, Math.max(0, until - Date.now())));
    await checkPage(page);
  }
}

async function greetingSetting(page) {
  return evaluatePage(page, () => {
    const labelPattern = /^(启用招呼语|自动打招呼|沟通时自动发送(?:打招呼语)?|默认打招呼)$/;
    const selector = 'input[type=checkbox],[role=switch],.ui-switch,.el-switch,.switch';
    const visible = (node) => node.getClientRects().length && getComputedStyle(node).visibility !== "hidden";
    const matchesLabel = (text) => labelPattern.test((text || "").replace(/\s+/g, " ").trim().replace(/[：:]$/, ""));
    const controls = [...document.querySelectorAll(selector)].filter((node) =>
      visible(node) || (node.matches("input[type=checkbox]") && node.closest(".ui-switch,.el-switch,.switch") &&
        visible(node.closest(".ui-switch,.el-switch,.switch")))
    );
    const matched = controls.filter((node) =>
      [node.getAttribute("aria-label"), node.title, node.innerText, node.parentElement?.innerText,
        ...[...(node.labels || [])].map((label) => label.innerText),
        ...(node.getAttribute("aria-labelledby") || "").split(/\s+/).map((id) => document.getElementById(id)?.innerText),
        ...[...(node.parentElement?.children || [])].filter((child) => child !== node).map((child) => child.innerText),
      ].some(matchesLabel)
    );
    const unique = matched.filter((node) => !matched.some((other) => other !== node && other.contains(node)));
    if (unique.length !== 1) return null;
    const wrapper = unique[0];
    const inputs = [...wrapper.querySelectorAll("input[type=checkbox]")];
    if (inputs.length > 1) return null;
    const input = wrapper.matches("input[type=checkbox]") ? wrapper : inputs[0];
    const aria = wrapper.getAttribute("aria-checked");
    const checked = input ? input.checked : aria === "true" || aria === "false" ? aria === "true"
      : wrapper.matches(".ui-switch") ? wrapper.classList.contains("ui-switch-checked")
      : wrapper.matches(".el-switch") ? wrapper.classList.contains("is-checked") : null;
    return checked;
  });
}

const result = {
  status: "success", kept_pages: [], results: [], sent_now: 0, stop_reason: "", error: "",
  preset_greeting_warning: "请先关闭 BOSS 直聘的预设或自动打招呼。点击「立即沟通」可能触发平台自身的预设问候。",
};

await finishRun("jobflow-boss-send", result, async (config, task) => {
  const mode = config.mode ?? "prefill_only";
  if (!["prefill_only", "auto_send"].includes(mode)) throw new Error("Unknown BOSS send mode");
  const limit = config.daily_limit ?? 20;
  const sentToday = config.sent_today_count ?? 0;
  if (![limit, sentToday].every((count) => Number.isSafeInteger(count) && count >= 0)) {
    throw new Error("BOSS daily limit and sent count must be nonnegative integers");
  }
  const delay = seconds(config.delay_seconds, 45, 120);
  const dwell = seconds(config.dwell_seconds, 8, 15);
  const handled = new Map();
  const items = config.items || [];
  const checkpoint = () => writeCheckpoint(config._checkpoint_path, result);
  let settings;
  let reusablePage;
  let lastPage;
  const deadline = config.deadline_ms;
  const requireTime = () => {
    if (!Number.isFinite(deadline) || Date.now() >= deadline) throw new Error("BOSS operation deadline reached");
  };
  result.batch_id = config.batch_id;
  if (mode === "auto_send") {
    if (config.auto_greeting_disabled !== true || !(config.greeting_valid_until_ms > Date.now())) {
      throw new Error("BOSS greeting-off state must be verified before delivery");
    }
    requireTime();
    settings = await getWorkPage(task);
    await navigate(settings, "https://www.zhipin.com/web/geek/notify-set?type=greetSet");
    const until = Date.now() + 4500;
    let checked = null;
    do {
      await checkPage(settings);
      checked = await greetingSetting(settings);
      if (checked !== null) break;
      await sleep(350);
    } while (Date.now() < until);
    if (checked !== false) {
      result.status = "greeting_verification_required";
      result.batch_completed = true;
      return;
    }

  }

  for (const [index, item] of items.entries()) {
    const record = (entry, status, detail) => ({
      opportunity_id: entry.opportunity_id, item_status: status, detail, timestamp: new Date().toISOString(),
    });
    const waitMs = mode === "auto_send" ? (dwell[1] + (lastPage ? delay[1] : 0)) * 1000 : 0;
    if (Date.now() + waitMs >= deadline) {
      result.status = "partial";
      result.stop_reason = "operation_deadline";
      result.results.push(...items.slice(index).map((entry) => record(entry, "skipped_deadline", "New confirmation needed")));
      break;
    }
    if (mode === "auto_send" && sentToday + result.sent_now >= limit) {
      result.status = "daily_limit_reached";
      result.stop_reason = "daily_limit_reached";
      result.results.push(...items.slice(index).map((entry) => record(entry, "skipped_limit", "Daily send limit reached")));
      break;
    }
    const row = record(item, "failed", "");
    result.results.push(row);
    let page = lastPage;
    let sendAttempted = false;
    try {
      if (lastPage && mode === "auto_send") await pacedWait(lastPage, delay);
      requireTime();
      const url = bossUrl(item.source_url);
      const jobId = bossJobId(url);
      if (!jobId) throw new Error("BOSS source URL has no recognizable job identifier");
      if (handled.has(jobId)) {
        row.item_status = handled.get(jobId);
        row.detail = "Job already handled in this batch";
        continue;
      }
      const greeting = typeof item.greeting_text === "string" ? item.greeting_text.trim() : "";
      if (!greeting) throw new Error("Greeting text is empty");
      page = reusablePage || (settings || result.kept_pages.length ? await task.newPage() : await getWorkPage(task));
      reusablePage = page;
      lastPage = page;
      await navigate(page, url.href);
      if (mode === "auto_send") await pacedWait(page, dwell);
      else await checkPage(page);
      const liveId = bossJobId(bossUrl(await page.url()));
      let state = await evaluatePage(page, readBoss);
      if ((liveId && liveId !== jobId) || (state.jobId && state.jobId !== jobId)) {
        throw new Error("BOSS job identifier differs from the configured item");
      }
      if (state.closed) {
        row.item_status = "job_closed";
        row.detail = "BOSS shows the job is closed";
        result.status = "partial";
        continue;
      }
      if (liveId !== jobId && state.jobId !== jobId) throw new Error("BOSS job identifier could not be verified");
      if (!matchesExpected(state.jobTitle, item.raw_title || item.job_title) ||
          !matchesExpected(state.company, item.raw_company || item.company_name)) {
        throw new Error("BOSS job mismatch: company and title must both match the configured item");
      }
      if (state.continuing || state.history || state.outgoing.length) {
        handled.set(jobId, "already_contacted");
        row.item_status = "already_contacted";
        row.detail = "BOSS shows an existing conversation";
        continue;
      }
      if (state.button !== "立即沟通" || !state.buttonSelector) throw new Error("Open status could not be confirmed from an enabled 立即沟通 button");
      if (mode === "prefill_only") {
        result.kept_pages.push(page.label);
        reusablePage = null;
        handled.set(jobId, "ready_for_manual_chat");
        Object.assign(row, { item_status: "ready_for_manual_chat", page_label: page.label, greeting_text: item.greeting_text });
        continue;
      }
      await checkPage(settings);
      if (state.preset || await greetingSetting(settings) !== false) {
        row.item_status = "skipped_greeting_verification";
        result.status = "greeting_verification_required";
        result.stop_reason = "greeting_verification_required";
        break;
      }
      await checkPage(page);
      requireTime();
      row.item_status = "outcome_unknown";
      result.kept_pages.push(page.label);
      await checkpoint();
      requireTime();
      sendAttempted = true;
      const click = await clickPage(page, state.buttonSelector, { label: "Open verified BOSS conversation" });
      if (click?.dialog) throw new BrowserPause("paused_risk", "Browser displayed a dialog when opening the conversation");
      if (click?.popups?.length > 1) {
        for (const popup of click.popups) await checkPage(task.page(popup.label));
        throw new Error("BOSS opened more than one possible conversation");
      }
      if (click?.popups?.length === 1) {
        await checkPage(page);
        page = task.page(click.popups[0].label);
        lastPage = page;
        if (!result.kept_pages.includes(page.label)) result.kept_pages.push(page.label);
      }
      for (let attempt = 0; attempt < 10; attempt++) {
        await checkPage(page);
        state = await evaluatePage(page, readBoss);
        if (state.editor || state.closed || state.history || state.outgoing.length || state.preset) break;
        await sleep(350, 550);
      }
      const chatId = bossJobId(bossUrl(await page.url()));
      if ((chatId && chatId !== jobId) || (state.jobId && state.jobId !== jobId)) throw new Error("BOSS opened a different job conversation");
      if (state.closed) {
        row.item_status = "job_closed";
        row.detail = "The conversation shows the job is closed";
        result.status = "partial";
        continue;
      }
      if (state.history || state.outgoing.length) {
        handled.set(jobId, "already_contacted");
        row.item_status = "already_contacted";
        row.detail = "The conversation already contains messages";
        continue;
      }
      if (state.preset || !state.editor || state.draft.trim()) throw new Error("No empty and unambiguous BOSS chat editor was available");
      await fillPage(page, state.editor, greeting);
      await checkPage(page);
      state = await evaluatePage(page, readBoss);
      if (state.closed) {
        row.item_status = "job_closed";
        row.detail = "The conversation shows the job is closed";
        result.status = "partial";
        continue;
      }
      if (state.history || state.outgoing.length) {
        handled.set(jobId, "already_contacted");
        row.item_status = "already_contacted";
        row.detail = "Messages appeared before sending";
        continue;
      }
      if (state.draft.trim() !== greeting) throw new Error("BOSS chat editor did not retain the greeting");

      if (!state.send || state.preset || state.closed || state.sendFailed || state.sendPending) {
        throw new Error("No unambiguous Send button was available");
      }
      row.item_status = "outcome_unknown";
      row.detail = "Send could not be confirmed; reconcile this conversation before another attempt";
      if (!result.kept_pages.includes(page.label)) result.kept_pages.push(page.label);
      await checkpoint();
      requireTime();
      const receipt = await clickPage(page, state.send, { label: "Send reviewed BOSS greeting" });
      if (receipt?.dialog) throw new BrowserPause("paused_risk", "Browser displayed a dialog after the Send click");

      const confirmed = (view) => !view.sendFailed && !view.sendPending && !view.draft.trim() &&
        view.outgoing.some((message) => message.trim() === greeting);
      let persisted = false;
      for (let attempt = 0; attempt < 10; attempt++) {
        await checkPage(page);
        const view = await evaluatePage(page, readBoss);
        if (view.sendFailed) break;
        if (confirmed(view)) {
          await pacedWait(page, [2, 2]);
          persisted = confirmed(await evaluatePage(page, readBoss));
          break;
        }
        await sleep(350, 550);
      }
      if (!persisted) throw new Error("Send could not be verified");
      result.sent_now++;
      handled.set(jobId, "already_contacted");
      row.item_status = "verified_sent";
      row.detail = "Outgoing greeting remained visible without a send error";
      result.kept_pages = result.kept_pages.filter((label) => label !== page.label && label !== reusablePage?.label);
      await checkpoint().catch(() => {});
      if (item.proof_path) {
        try {
          const filename = absolute(item.proof_path, "proof_path");
          await fs.mkdir(path.dirname(filename), { recursive: true, mode: 0o700 });
          await withTimeout(page.screenshot({ path: filename }), 10000, "BOSS proof screenshot");
          await fs.chmod(filename, 0o600);
          Object.assign(row, { proof_saved: true, proof_path: item.proof_path });
        } catch {
          row.proof_saved = false;
        }
      }
    } catch (error) {
      row.item_status = sendAttempted ? "outcome_unknown" : "failed";
      if (sendAttempted) result.stop_reason = "send_unconfirmed";
      try {
        if (page) await checkAfterError(page, error);
      } catch (blocked) {
        if (!sendAttempted) {
          row.item_status = blocked.status === "paused_risk" ? "paused_risk" : "failed";
          row.detail = blocked.message;
        }
        throw blocked;
      }
      if (!sendAttempted) row.detail = "BOSS 操作未完成，请核对页面状态";
      result.status = "partial";
      if (sendAttempted) break;
    } finally {
      row.timestamp = new Date().toISOString();
      await checkpoint();
    }
  }
  result.batch_completed = true;
});
