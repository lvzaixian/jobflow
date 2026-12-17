"use strict";

const byId = id => document.getElementById(id);
const all = selector => Array.from(document.querySelectorAll(selector));
const el = (tag, className = "", ...children) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children);
  return node;
};
function button(caption, action, className = "button") {
  const node = el("button", className, caption);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}
function badge(text, tone = "") {
  return el("span", "badge " + tone, text);
}
function option(value, label = value) {
  const node = el("option", "", label);
  node.value = value;
  return node;
}
function externalLink(value, label) {
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" && url.protocol !== "http:") return null;
    const link = el("a", "", label);
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch {
    return null;
  }
}
async function api(path, method = "GET", payload, {timeout, signal} = {}) {
  const controller = new AbortController();
  const slowAuth = path.startsWith("auth/mail") || path === "auth/probe";
  const timer = setTimeout(() => controller.abort(), timeout ?? (slowAuth ? 65000 : 25000));
  const request = {method, cache: "no-store",
    signal: signal ? AbortSignal.any([signal, controller.signal]) : controller.signal};
  if (payload !== undefined) {
    request.headers = {"Content-Type": "application/json"};
    request.body = JSON.stringify(payload);
  }
  try {
    const response = await fetch("/api/" + path, request).catch(() => {
      throw new Error("暂时连不上工作台，请稍后再试。");
    });
    const result = await response.json().catch(() => null);
    if (request.signal.aborted) throw request.signal.reason;
    if (!response.ok) {
      if (response.status === 503 && result?.retryable) {
        throw new Error("后台正在更新数据，请几秒后再试。");
      }
      const messages = {
        400: "请检查填写内容后再试。", 403: "请从本机工作台打开此页面。",
        404: "这条记录暂时找不到了，请刷新后再试。", 409: "岗位状态已更新，请刷新后查看。",
        422: "请检查填写内容后再试。",
      };
      const error = [400, 409, 422].includes(response.status) && typeof result?.error === "string"
        ? result.error : "";
      const reasons = error && Array.isArray(result.errors) ? result.errors.filter(reason => !error.includes(reason)) : [];
      throw new Error((error ? [error, ...reasons].join("；") : "") ||
        messages[response.status] || "暂时无法读取或保存，请稍后再试。");
    }
    if (result === null) throw new Error("暂时无法读取工作台的数据，请刷新后再试。");
    return result;
  } catch (error) {
    if (signal?.aborted) throw signal.reason;
    if (controller.signal.aborted) {
      throw new Error(method === "GET" ? "工作台响应超时，请稍后再试。"
        : "请求等待时间较长，修改可能仍在处理中，请刷新确认后再操作。");
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}
let noticeTimer;
function notice(message, error = false) {
  const status = byId("notice");
  status.classList.toggle("error", error);
  status.textContent = message;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { status.textContent = ""; }, error ? 6500 : 3200);
}
async function run(action, control) {
  if (control) control.disabled = true;
  try {
    return await action();
  } catch (error) {
    notice(error.message, true);
  } finally {
    if (control) control.disabled = false;
  }
}

function arcSource(job) {
  return job.best_source || job.sources?.find(source => source.source_status === "open") || {};
}
function isRealResumePath(value) {
  const text = String(value || "").trim();
  return Boolean(text && !text.startsWith("demo://"));
}
function availableResume(row, snapshot = false) {
  if (!snapshot) {
    const png = String(row.resume_png_path || "");
    const pdf = String(row.resume_pdf_path || "");
    return {png: isRealResumePath(png), pdf: isRealResumePath(pdf), demo: pdf.startsWith("demo://")};
  }
  const content = row.content_snapshot || {};
  const path = String(row.resume_snapshot_path || "");
  const png = String(content.resume_png_path || (/\.png$/i.test(path) ? path : ""));
  const pdf = String(content.resume_pdf_path || (/\.pdf$/i.test(path) ? path : ""));
  return {
    png: isRealResumePath(png),
    pdf: isRealResumePath(pdf),
    demo: path.startsWith("demo://") || pdf.startsWith("demo://"),
  };
}
function renderReviewRail() {
  const rail = byId("review-rail");
  const scroll = rail.scrollTop;
  const jobs = reviewRows().map(material => {
    const job = material.opportunity;
    const row = button("", event => selectMaterial(material.opportunity_id, event.detail === 0), "rail-job");
    row.dataset.material = material.opportunity_id;
    if (material.opportunity_id === selectedMaterial) {
      row.classList.add("active");
      row.setAttribute("aria-current", "true");
    }
    const approved = material.review_status === "approved";
    row.append(el("strong", "", job.company_name), el("small", "", job.job_title),
      el("span", "metadata", channelBadge(material.channel_type),
        badge(approved ? "已通过" : "待审阅", approved ? "st-approved" : "st-draft")));
    return row;
  });
  rail.replaceChildren(...(jobs.length ? jobs : [el("p", "empty", "准备完成的岗位会出现在这里。")]));
  rail.scrollTop = scroll;
}
function selectMaterial(id, focusRail = false) {
  if (reviewSaving || !id) return;
  selectedMaterial = id;
  renderReview();
  const active = byId("review-rail").querySelector('[aria-current="true"]');
  if (active && tab === "prepare") {
    if (focusRail) active.focus({preventScroll: true});
    active.scrollIntoView({block: "nearest"});
  }
}
function nextMaterial(delta, pending = false) {
  const rows = reviewRows();
  const index = rows.findIndex(row => row.opportunity_id === selectedMaterial);
  if (!pending) return rows[index + delta]?.opportunity_id;
  const rest = [...rows.slice(index + 1), ...rows.slice(0, index)];
  return (rest.find(material => material.review_status === "draft") || rows[index + 1])?.opportunity_id;
}

function editable(editor, label, key, data, update, config = {}) {
  const input = el(config.rows ? "textarea" : "input");
  if (config.rows) input.rows = config.rows;
  else input.type = config.type || "text";
  input.value = data[key] ?? "";
  input.addEventListener("input", () => update(key, input.value));
  const group = el("label", "", el("span", "", label), input);
  editor.append(group);
  return [input, group];
}
function emailValid(address) {
  const local = "[A-Za-z0-9!#$%&'*+/=?^_{}|~\\x60-]+";
  const domain = "[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?";
  const format = new RegExp("^" + local + "(?:\\." + local + ")*@(?:" + domain
    + "\\.)+(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{1,58}[A-Za-z0-9])$");
  return address.length <= 254 && address.split("@")[0].length <= 64
    && !/\s/.test(address) && format.test(address);
}
function renderEmail(editor, data, update) {
  const connection = el("div", "banner auth-mail-banner");
  editor.append(connection);
  renderMailIndicator(connection, summary?.auth_summary);
  const [recipient, group] = editable(editor, "收件邮箱", "email_to", data, update, {type: "email"});
  const indicator = badge("", "");
  indicator.setAttribute("aria-live", "polite");
  group.firstChild.append(" ", indicator);
  const validate = () => {
    const valid = emailValid(recipient.value);
    indicator.className = "badge " + (valid ? "st-approved" : "st-warn");
    indicator.textContent = valid ? "邮箱格式正确" : recipient.value ? "请检查邮箱格式" : "待填写";
    recipient.setAttribute("aria-invalid", String(!valid));
  };
  recipient.addEventListener("input", validate);
  validate();
  editable(editor, "邮件主题", "email_subject", data, update);
  editable(editor, "附件文件名", "attachment_name", data, update);
  const namingRule = data.naming_rule || arcSource(data.opportunity).naming_rule;
  if (namingRule) editor.append(el("p", "context-note", "JD 命名要求 · " + namingRule));
  editable(editor, "邮件正文", "email_body", data, update, {rows: 8});
  editor.append(attachmentBox(data));
}
function fileSize(bytes) {
  if (bytes == null || !Number.isFinite(Number(bytes)) || bytes < 0) return "";
  if (bytes < 1024) return bytes + " B";
  return bytes < 1048576 ? (bytes / 1024).toFixed(1) + " KB" : (bytes / 1048576).toFixed(1) + " MB";
}

function attachmentBox(data) {
  const attachments = data.extra_attachments || [];
  const missing = attachments.filter(file => file.status === "missing");
  const included = attachments.filter(file => file.status !== "missing");
  const box = el("section", "attachment-box", el("h3", "", "附加材料"));
  if (!attachments.length) box.append(el("p", "muted", "暂无附加材料"));
  if (included.length) box.append(el("ul", "attachment-list", ...included.map(file => {
    const name = file.name || file.url || "未命名附件";
    const isLink = ["link", "url", "body_link"].includes(file.kind) || file.status === "body_link";
    const label = isLink ? "正文链接" : fileSize(file.size_bytes);
    return el("li", "", (isLink && externalLink(file.url, name)) || name,
      ...(label ? [el("small", "muted", " · " + label)] : []),
      ...(file.required_by_jd ? [el("small", "muted", " · 岗位要求")] : []));
  })));
  if (missing.length) {
    const names = missing.map(file => file.name || "岗位所需材料").join("、");
    const job = data.opportunity;
    box.append(el("p", "context-note", badge("缺件", "st-warn"), " " + names),
      promptCard({title: "补齐附加材料",
        prompt: `请给「${job.company_name} · ${job.job_title}」补齐岗位要求的材料（${names}），从我的资料里找到对应文件或链接，加入邮件附件或正文。`}));
  }
  return box;
}

function renderBoss(editor, data, update) {
  const source = arcSource(data.opportunity);
  const details = [data.opportunity.company_name, source.team, source.hr_active, source.eligibility].filter(Boolean);
  editor.append(el("p", "muted", details.join(" · ")));
  const [greeting, group] = editable(editor, "BOSS 打招呼用语", "greeting_text", data, update, {rows: 7});
  const counter = el("span", "limit");
  const hook = el("mark");
  const tail = el("span", "muted");
  const preview = el("p", "boss-hook", hook, tail);
  const warning = el("p", "context-note");
  warning.setAttribute("aria-live", "polite");
  const updateHook = () => {
    const chars = Array.from(greeting.value);
    const first = chars.slice(0, 20).join("");
    hook.textContent = first || "开场白写好后在此预览";
    tail.textContent = chars.length > 20 ? "…" : "";
    const warnings = [];
    if (/^\s*(您好|请问|在吗)/u.test(first)) warnings.push("可以把最相关的经历放到寒暄前面。");
    if (chars.length > 120) warnings.push("已超过 120 字，可以再精简一点。");
    warning.textContent = warnings.join(" ");
    warning.hidden = !warnings.length;
    counter.textContent = chars.length + " 字";
  };
  greeting.addEventListener("input", updateHook);
  updateHook();
  group.append(counter);
  const greetingStatus = el("p", "banner boss-greeting-status");
  renderBossGreetingStatus(greetingStatus, summary?.auth_summary);
  editor.append(el("section", "attachment-box", el("h3", "", "HR 首屏前 20 字"), preview, warning), greetingStatus);
}

function unpackPortalAnswers(raw) {
  const {portal_answers, field_answers, open_answers, ...flat} = raw;
  const open = Array.isArray(open_answers)
    ? Object.fromEntries(open_answers.filter(item => typeof item?.question === "string").map(item => [item.question, item.answer]))
    : {...open_answers};
  return {flat: {...(portal_answers || field_answers), ...flat}, open};
}

function portalField(table, field, value, save, hasResume) {
  const key = field.id || field.label;
  if (!key) return;
  const fileField = field.type === "file";
  const label = field.label || key;
  const limit = field.max_length ?? field.maxLength;
  let input;
  if (field.ambiguous && !field.id) {
    input = el("span", "muted", "请在官网核对这道同名题");
    table.append(el("tr", "missing", el("th", "", label), el("td", "", input)));
    return;
  }
  if (fileField) {
    input = el("span", "muted", field.resumeUpload
      ? (hasResume ? "将自动上传准备好的简历" : "还需准备简历") : "手动上传补充附件");
  } else if (["select", "radio"].includes(field.type) && field.options?.length) {
    input = el("select", "", option("", "请选择"), ...field.options.map(value => option(value)));
    if (value && !field.options.includes(value)) input.append(option(value));
    input.value = value;
  } else if (field.type === "textarea") {
    input = el("textarea");
    input.rows = field.open ? 5 : 2;
    input.value = value;
  } else {
    input = el("input");
    input.type = field.type === "date" && (!value || /^\d{4}-\d{2}-\d{2}$/.test(value)) ? "date" : "text";
    input.value = Array.isArray(value) ? value.join("，") : value;
  }
  const length = Number.isInteger(limit) && limit >= 0 && !fileField ? el("small", "limit") : null;
  const heading = el("th", "", label + (field.required ? " *" : ""));
  heading.scope = "row";
  const row = el("tr", "", heading, el("td", "", input, ...(length ? [length] : [])));
  const renderStatus = () => {
    const missing = fileField ? !field.resumeUpload || !hasResume : !input.value.trim();
    row.classList.toggle("missing", Boolean(field.required && missing));
    if (!length) return;
    const exceeded = input.value.length > limit;
    length.classList.toggle("is-error", exceeded);
    length.textContent = `${input.value.length} / ${limit} 字` +
      (exceeded ? " · 已超出官网字数上限，自动填表将跳过，请先精简" : "");
  };
  renderStatus();
  if (!fileField) {
    input.setAttribute("aria-label", label);
    if (length) {
      length.id = "portal-limit-" + table.children.length;
      input.setAttribute("aria-describedby", length.id);
    }
    if (field.required) input.setAttribute("aria-required", "true");
    if (field.placeholder && input.tagName !== "SELECT") input.placeholder = field.placeholder;
    input.addEventListener("input", () => {
      save(input.value);
      renderStatus();
    });
  }
  table.append(row);
}
function renderPortal(editor, data, update) {
  const source = arcSource(data.opportunity);
  const defaultURL = externalLink(source.apply_target, "") ? source.apply_target : source.source_url;
  const [urlInput] = editable(editor, "投递网址", "portal_url", {...data, portal_url: data.portal_url || defaultURL}, update, {type: "url"});
  const urlRow = el("p");
  const updateLink = () => {
    const link = externalLink(urlInput.value, "查看投递页面 ↗");
    urlRow.replaceChildren(...(link ? [link] : []));
    urlRow.hidden = !link;
  };
  urlInput.addEventListener("input", updateLink);
  updateLink();
  editor.append(urlRow, el("h3", "", "附件"));
  const name = data.attachment_name || String(data.resume_pdf_path || "").split(/[\\/]/).pop();
  editor.append(el("ul", "attachment-list", el("li", "", name || "待准备简历")));
  const schema = data.portal_schema || {};
  const questions = schema.open_questions || [];
  const matchesQuestion = field => questions.some(question => (question.id && question.id === field.id)
    || (field.category === "open_question" && (question.question === field.label
      || Boolean(question.selector_hint && question.selector_hint === field.selector_hint))));
  const rows = [
    ...(schema.fields || []).filter(field => !matchesQuestion(field))
      .map(field => ({...field, open: field.category === "open_question"})),
    ...questions.map(question => ({...question, label: question.question, type: "textarea", open: true})),
  ];
  editor.append(el("h3", "", "网申表格与问答"));
  if (!rows.length) {
    const job = data.opportunity;
    editor.append(promptCard({title: "预检官网投递字段",
      prompt: `请查看「${job.company_name} · ${job.job_title}」的官网投递页，列出必填字段和开放题，根据我的资料准备回答并同步到「材料与审阅」。请停在提交前。`}));
    return;
  }
  let raw = data.portal_answers_json || data.portal_answers || {};
  const {flat, open} = unpackPortalAnswers(raw);
  const files = rows.filter(field => field.type === "file");
  const resumeName = /简历|resume|curriculum vitae|\bcv\b/i;
  const secondaryName = /作品集|成绩单|照片|证件|证明|英文简历|portfolio|transcript|photo|cover letter|english (?:cv|resume)/i;
  const resumeSlot = files.find(field => resumeName.test(field.label || "") && !secondaryName.test(field.label || ""))
    || (files.length === 1 && schema.has_resume_upload && !secondaryName.test(files[0].label || "") ? files[0] : null);
  const uniqueLabel = label => rows.filter(field => field.label === label).length === 1;
  const table = el("table", "portal-table");
  const body = el("tbody");
  const required = rows.filter(field => field.required && (field.id || field.label)).length;
  const completeness = badge("");
  completeness.setAttribute("aria-live", "polite");
  function renderCompleteness() {
    const missing = body.querySelectorAll(".missing").length;
    completeness.textContent = `必填已齐 ${required - missing} / ${required}`;
    completeness.className = "badge " + (missing ? "st-warn" : "st-approved");
  }
  for (const field of rows) {
    const key = field.id || field.label;
    const label = field.label;
    const unique = uniqueLabel(label);
    const question = unique ? label || key : key;
    const value = (field.open ? open[key] ?? (unique ? open[label] : undefined) : undefined)
      ?? flat[key] ?? (unique ? flat[label] : undefined) ?? "";
    portalField(body, {...field, ambiguous: field.open && !unique, resumeUpload: field === resumeSlot}, value, next => {
      if (field.open && question) {
        const openKey = Object.hasOwn(open, key) ? key : question;
        const previous = raw.open_answers;
        const openAnswers = Array.isArray(previous)
          ? [...previous.filter(item => item?.question !== openKey), {question: openKey, answer: next}]
          : {...previous, [openKey]: next};
        raw = {...raw, open_answers: openAnswers};
        // The delivery reader also accepts legacy flat answers, including field IDs.
        raw[key] = next;
      } else {
        raw = {...raw, [key]: next};
      }
      update("portal_answers_json", raw);
    }, Boolean(data.resume_pdf_path));
  }
  if (rows.some(field => field.open && !uniqueLabel(field.label))) {
    editor.append(el("p", "muted", "有重复题目名称，请在官网停页时核对每题答案。"));
  }
  body.addEventListener("input", renderCompleteness);
  renderCompleteness();
  table.append(body);
  editor.append(completeness, table);
}

let reviewFilter = "";

function reviewRows() {
  return state.materials.filter(row => !reviewFilter || row.review_status === reviewFilter);
}

function closeReviewPanels() {
  setInlinePrompt("review-assist-panel", "review-assist", false);
  setInlinePrompt("review-bulk-confirm", "review-bulk", false);
}

function pendingReviews() {
  return state.materials.filter(row => row.review_status === "draft");
}

function renderReviewToolbar() {
  byId("review-toolbar").hidden = !state.materials.length;
  byId("dispatch-toggle").disabled = !state.materials.some(row => row.review_status === "approved");
  byId("review-bulk").disabled = reviewSaving || !pendingReviews().length;
  if (!pendingReviews().length && !reviewSaving) setInlinePrompt("review-bulk-confirm", "review-bulk", false);
}

function bulkReviewResult(approved, skipped) {
  const target = byId("review-bulk-result");
  target.hidden = false;
  target.replaceChildren(el("strong", "", `已通过 ${approved.length} 份，跳过 ${skipped.length} 份。`),
    ...(skipped.length ? [el("ul", "", ...skipped.map(row =>
      el("li", "", [row.company_name, row.job_title].filter(Boolean).join(" · ") || row.opportunity_id,
        " — " + (row.errors || []).join("；"))))] : []));
}

function renderReview() {
  const pane = byId("review-pane");
  renderReviewToolbar();
  const rows = reviewRows();
  byId("workbench").hidden = !rows.length;
  const empty = byId("prepare-empty");
  empty.hidden = Boolean(rows.length);
  if (!rows.length) {
    empty.replaceChildren(state.materials.length
      ? emptyCard("当前筛选暂无材料", "可切换审阅状态查看其他材料。")
      : emptyCard("准备第一份投递材料",
        "从想投的岗位开始，助手准备好的简历和文案会汇总到这里。",
        button("前往查看想投", () => navigate("jobs", "shortlist"), "button primary"),
        ...(shortlistCount() ? [promptDrawer({items: prepareExamples})] : [])));
    return;
  }
  const material = rows.find(row => row.opportunity_id === selectedMaterial) || rows[0];
  selectedMaterial = material.opportunity_id;
  renderReviewRail();
  const id = material.opportunity_id;
  const job = material.opportunity;
  const data = {...material, ...unsavedMaterials.get(id)};
  // DB exposes raw JSON and parsed aliases. The editor works exclusively with objects.
  if (typeof data.portal_answers_json === "string") data.portal_answers_json = data.portal_answers;
  const heading = el("div", "review-title", el("h2", "", job.company_name + " · " + job.job_title));
  const editor = el("div", "editor");
  const changes = {...unsavedMaterials.get(id)};
  const update = (key, value) => {
    changes[key] = value;
    unsavedMaterials.set(id, changes);
  };
  const editors = {email: renderEmail, boss: renderBoss, portal: renderPortal};
  editors[material.channel_type](editor, data, update);
  const preview = resumePreview(id, availableResume(material));
  const grid = el("div", "review-grid", el("div", "resume-cell", preview), editor);

  const approve = button("通过审阅并看下一份", () => save(true), "button primary");
  approve.id = "approve-material";
  const saveOnly = button("保存修改", () => save(false));
  const mark = button("标记为已投", event => markApplied(job, event.currentTarget));
  const withdraw = button("撤回为草稿", () => save(false, true));
  const footer = el("div", "review-foot", saveOnly, approve,
    ...(material.review_status === "approved" ? [withdraw] : []), mark);
  async function save(approval, withdrawal = false) {
    if (reviewSaving || writingJobs.has(id)) return;
    const changed = Object.keys(changes).length > 0;
    if (!changed && !approval && !withdrawal) return notice("材料已保存");
    const next = approval ? nextMaterial(1, true) : null;
    const controls = [saveOnly, approve, mark, withdraw];
    reviewSaving = true;
    writingJobs.add(id);
    editor.inert = true;
    controls.forEach(control => { control.disabled = true; });
    let updated = false;
    try {
      const path = "materials/" + encodeURIComponent(id);
      if (changed) {
        mergeRow("materials", await api(path, "PATCH", {...changes, review_status: "draft"}));
        unsavedMaterials.delete(id);
        updated = true;
      }
      if (approval || (withdrawal && !changed)) {
        mergeRow("materials", await api(path + "/approve", "POST", {approved: approval}));
        updated = true;
      }
      if (next) selectedMaterial = next;
      syncAfterSave(approval ? "已通过审阅" : withdrawal ? "已撤回为草稿" : "材料已保存");
    } catch (error) {
      if (updated) refreshSummaryOnly(true).catch(() => {});
      notice(updated ? "修改已保存，审阅操作未完成。" + error.message : error.message, true);
    } finally {
      reviewSaving = false;
      writingJobs.delete(id);
      editor.inert = false;
      controls.forEach(control => { control.disabled = false; });
      if (updated) {
        if (tab === "prepare") {
          renderReview();
          if (approval && next) byId("review-rail").querySelector('[aria-current="true"]')?.focus();
        } else if (tab === "deliver") renderLedger();
      } else renderReviewToolbar();
    }
  }
  pane.replaceChildren(heading, grid, footer);
}

function jsonValue(value) {
  if (typeof value !== "string") return value;
  try { return JSON.parse(value); } catch { return value; }
}
function snapshotViewer(application) {
  const details = el("dl");
  const content = application.content_snapshot || {};
  const lines = [
    ["收件邮箱", content.email_to], ["邮件主题", content.email_subject],
    ["邮件正文", content.email_body], ["附件", content.attachment_name],
    ["开场白", content.greeting_text], ["网申网址", content.portal_url],
  ];
  const answers = jsonValue(content.portal_answers || content.portal_answers_json);
  const schema = jsonValue(content.portal_schema || content.portal_schema_json) || {};
  const labels = new Map([
    ...(schema.fields || []).map(field => [field.id, field.label]),
    ...(schema.open_questions || []).map(question => [question.id, question.question]),
  ]);
  if (answers && typeof answers === "object") {
    const {flat, open} = unpackPortalAnswers(answers);
    const display = new Map(Object.entries(flat).map(([field, value]) => [labels.get(field) || field, value]));
    for (const [field, value] of Object.entries(open)) display.set(labels.get(field) || field, value);
    for (const [field, value] of display) {
      lines.push([field, typeof value === "string" ? value : JSON.stringify(value)]);
    }
  } else if (answers) {
    lines.push(["网申回答", answers]);
  }
  for (const [label, value] of lines) {
    if (value) details.append(el("dt", "", label), el("dd", "", el("pre", "", String(value))));
  }
  if (!details.childNodes.length) details.append(el("p", "muted", "暂无投递时保存的内容。"));
  return el("div", "snapshot", details,
    resumePreview(application.opportunity_id, availableResume(application, true), "application"));
}
const applicationStages = ["已投", "已读", "笔试测评", "约面", "面试中", "已拿Offer", "未通过", "已结束"];

function localAsset(value) {
  if (!value) return "";
  try {
    const url = new URL(value, location.href);
    return url.origin === location.origin && ["http:", "https:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

function snapshotImage(application) {
  if (summary?.demo_mode || availableResume(application, true).demo) return "";
  const url = localAsset(application.content_snapshot?.resume_png_url);
  return url || (availableResume(application, true).png
    ? "/api/files/resume/" + encodeURIComponent(application.opportunity_id) + "/png?view=application" : "");
}

function thumbnail(url, alt) {
  const img = el("img");
  img.alt = alt;
  img.loading = "lazy";
  img.src = url;
  return img;
}

function receiptCard(proof, application) {
  const {meta = {}} = proof;
  const statuses = {sent: "已发送", smtp_accepted: "邮件服务器已接收", drafted: "已存草稿",
    draft: "已存草稿", draft_saved: "已存草稿", failed: "发送失败", outcome_unknown: "待核对"};
  const folder = meta.mailbox_decoded || meta.sent_folder_decoded || meta.folder;
  const synced = meta.sent_folder_synced === true;
  const archivedByGmail = meta.sent_archive === "provider_managed" || (meta.transport === "gmail_cli" && meta.status === "sent");
  const syncReasons = {sent_folder_missing: "找不到已发送文件夹", imap_append_failed: "邮箱拒绝保存副本",
    imap_unavailable: "邮箱同步服务不可用", imap_auth_failed: "邮箱同步授权失败",
    imap_sync_failed: "邮箱同步失败"};
  const manifest = meta.attachments_manifest || meta.attachment_manifest || meta.attachments || [];
  const rows = [
    ["状态", (meta.transport === "smtp" && meta.status === "sent" ? "邮件服务器已接收" : statuses[meta.status]) || meta.status || (proof.kind === "legacy_receipt" ? "历史记录" : "已发送")],
    ["发送时间", timestamp(meta.sent_at || application.applied_at || proof.captured_at)],
    ["收件邮箱", meta.recipient || meta.to || meta.email_to || application.content_snapshot?.email_to],
    ["已发送归档", archivedByGmail ? "由 Gmail 归档" : synced ? "已同步至「" + (folder || "已发送") + "」"
      : meta.sent_folder_synced === false ? "邮件已发出，副本尚未同步" : ""],
    ["同步状态", !synced && !archivedByGmail && syncReasons[meta.sent_sync_error]],
    ["Message-ID", meta.message_id], ["历史凭证", meta.receipt],
  ];
  const card = el("article", "receipt-card",
    el("div", "heading-line", el("h4", "", proof.label || "邮件发送回执"),
      ...(proof.demo ? [badge("演示")] : [])),
    el("dl", "receipt-fields", ...rows.filter(([, value]) => value)
      .map(([label, value]) => el("div", "", el("dt", "", label), el("dd", "", String(value))))));
  if (Array.isArray(manifest) && manifest.length) {
    card.append(el("strong", "", "附件清单"), el("ul", "attachment-list", ...manifest.map(file =>
      el("li", "", [file.name || file.filename, fileSize(file.size_bytes),
        file.sha256 ? "SHA-256 " + String(file.sha256).slice(0, 12) + "…" : ""].filter(Boolean).join(" · ")))));
  }
  return card;
}

function demoProofCard(proof, application) {
  if (["email_receipt", "legacy_receipt"].includes(proof.kind)) return receiptCard(proof, application);
  const boss = proof.channel === "boss";
  return el("article", "demo-proof",
    el("div", "heading-line", el("strong", "", boss ? "BOSS 沟通" : "官网申请表"), badge("演示", "mint")),
    el("p", "demo-proof-preview", (boss ? proof.meta?.message : proof.meta?.form) || proof.label || "投递留档"),
    el("small", "muted", timestamp(proof.captured_at)));
}

const proofLightbox = byId("proof-lightbox");
function openProofLightbox(label, content) {
  if (tour) endTour();
  byId("proof-title").textContent = label;
  byId("proof-content").replaceChildren(content);
  if (!proofLightbox.open) proofLightbox.showModal();
}
byId("proof-close").addEventListener("click", () => proofLightbox.close());
proofLightbox.addEventListener("click", event => {
  if (event.target === proofLightbox) proofLightbox.close();
});
proofLightbox.addEventListener("close", () => {
  if (!proofLightbox.open) byId("proof-content").replaceChildren();
});

function proofSection(application) {
  const proofs = application.proofs || [];
  if (!proofs.length) return null;
  return el("section", "proof-section", el("h4", "", "投递证明"), ...proofs.map(proof => {
    const label = proof.label || "投递证明";
    if (proof.demo) {
      return el("div", "proof-item", demoProofCard(proof, application),
        button("查看 " + label, () => openProofLightbox(label, demoProofCard(proof, application))));
    }
    if (["email_receipt", "legacy_receipt"].includes(proof.kind)) return receiptCard(proof, application);
    const url = localAsset(proof.image_url);
    if (!url) return el("p", "muted", label + " · " + timestamp(proof.captured_at));
    const control = button("", () => openProofLightbox(label, thumbnail(url, label)), "proof-thumbnail");
    control.append(thumbnail(url, label), el("span", "", label));
    return control;
  }));
}

function ledgerEntry(application) {
  const job = application.opportunity;
  const stage = el("select");
  stage.setAttribute("aria-label", job.company_name + " · " + job.job_title + " 的进展");
  const values = [...applicationStages];
  if (application.stage_note && !values.includes(application.stage_note)) values.push(application.stage_note);
  stage.append(...values.map(value => option(value)));
  stage.value = application.stage_note || "已投";
  stage.addEventListener("change", () => run(async () => {
    const previous = application.stage_note || "已投";
    try {
      const result = await api("applications/" + encodeURIComponent(application.opportunity_id), "PATCH",
        {stage_note: stage.value});
      mergeRow("applications", result);
      stage.value = result.stage_note || "已投";
      if (byId("deliver-stage").value) renderLedgerList();
      syncAfterSave("进展已更新");
    } catch (error) {
      stage.value = previous;
      throw error;
    }
  }, stage));
  const details = el("div", "ledger-content");
  details.id = "submission-" + application.opportunity_id;
  details.inert = true;
  const view = button("查看投递内容", () => {
    const open = details.inert;
    if (open && !details.childNodes.length) details.append(el("div", "", snapshotViewer(application)));
    details.inert = !open;
    view.setAttribute("aria-expanded", String(open));
    view.textContent = open ? "收起投递内容" : "查看投递内容";
  });
  view.setAttribute("aria-expanded", "false");
  view.setAttribute("aria-controls", details.id);
  const header = el("div", "",
    el("h3", "", job.company_name + " · " + job.job_title),
    el("div", "metadata", channelBadge(application.applied_channel), el("time", "", timestamp(application.applied_at))));
  const png = snapshotImage(application);
  const actions = el("div", "ledger-actions", stage, view);
  if (png) {
    const thumb = button("", () => openProofLightbox("投递时的简历", thumbnail(png, "投递时的简历")), "resume-thumbnail");
    thumb.setAttribute("aria-label", "放大投递时的简历");
    const image = thumbnail(png, "投递时的简历");
    image.addEventListener("error", () => thumb.remove(), {once: true});
    thumb.append(image);
    actions.append(thumb);
  }
  const note = el("textarea");
  note.rows = 2;
  note.value = unsavedNotes.get(job.opportunity_id) ?? job.user_note ?? "";
  note.addEventListener("input", () => unsavedNotes.set(job.opportunity_id, note.value));
  const followup = el("div", "notes ledger-followup",
    el("label", "", "跟进备注（笔试截止时间、面试时间、招聘联系人）", note),
    button("保存备注", event => writeJob(job.opportunity_id, event.currentTarget, async () => {
      const value = note.value;
      const updated = await api(jobPath(job.opportunity_id) + "/note", "POST", {note: value});
      updateJob(updated);
      if (unsavedNotes.get(job.opportunity_id) === value) unsavedNotes.delete(job.opportunity_id);
      notice("备注已保存");
    })));
  const snapshot = application.resume_snapshot_path;
  const interview = promptDrawer({toggleLabel: "💬 准备这场面试", items: [{
    title: "基于这次投递做模拟面试",
    prompt: `请结合我投递「${job.company_name} · ${job.job_title}」时的岗位描述和简历快照${snapshot ? "（" + snapshot + "）" : ""}，帮我整理可能的面试题并做一轮模拟面试。`,
  }]});
  const section = proofSection(application);
  return el("article", "ledger-entry", el("div", "ledger-row", header, actions), details, followup, interview,
    ...(section ? [section] : []));
}

const jobPath = id => "opportunities/" + encodeURIComponent(id);
function metadata(job, detailed = false) {
  const labels = detailed
    ? [job.company_name, job.city, job.attendance_terms, typeLabels[job.employment_type]]
    : [[job.company_name, job.city].filter(Boolean).join(" · ")];
  return el("div", "metadata", ...labels.filter(Boolean).map((label, index) =>
    detailed || index ? badge(label) : el("span", "", label)),
  badge(job.source_platform_label || platformLabels[job.source_platform] || "其他来源", "platform-" + job.source_platform),
  channelBadge(job.delivery_route, job.delivery_route_label),
  ...(!detailed && job.ai_fit_level ? [fitStars(job.ai_fit_level)] : []));
}
function fitStars(level) {
  const star = el("span", "fit-stars", "★".repeat(Math.min(Math.max(Number(level) || 0, 0), 3)));
  star.setAttribute("aria-label", "匹配度 " + level + " 星");
  return star;
}
function jobMutation(job, caption, endpoint, data, className) {
  return button(caption, event => {
    event.stopPropagation();
    return writeJob(job.opportunity_id, event.currentTarget, async () => {
      const result = await api(jobPath(job.opportunity_id) + "/" + endpoint, "POST", data);
      updateJob(result);
      if (tab === "jobs") {
        const previous = selectedJob;
        renderJobs({changedIds: [result.opportunity_id]});
        if (previous === selectedJob && selectedJob === result.opportunity_id) {
          renderJobDetail(selectedDetail || result, Boolean(selectedDetail));
        }
      }
      const message = endpoint === "star" ? (result.is_starred ? "已收藏" : "已取消收藏")
        : {queued: "已加入想投", ignored: "已忽略", candidate: "已恢复到发现岗位"}[result.status];
      syncAfterSave(message);
    });
  }, className);
}
function starButton(job) {
  const star = jobMutation(job, job.is_starred ? "★" : "☆", "star", {starred: !job.is_starred}, "button star");
  star.title = job.is_starred ? "取消收藏" : "收藏";
  star.setAttribute("aria-label", star.title);
  star.setAttribute("aria-pressed", String(Boolean(job.is_starred)));
  return star;
}
function wantButton(job) {
  return jobMutation(job, job.status === "queued" ? "取消想投" : "想投", "status",
    {status: job.status === "queued" ? "candidate" : "queued"}, job.status === "queued" ? "button picked" : "button primary");
}
function jobCard(job) {
  const id = job.opportunity_id;
  const title = button(job.job_title, () => selectJob(id, {open: true}), "job-title");
  title.dataset.jobTitle = id;
  const card = el("article", "job-card",
    el("div", "job-heading", title, el("span", "salary-tag", job.salary_text || "")),
    metadata(job),
    ...(job.admitted === 0 ? [el("div", "filtered-job", badge("已筛除", "warm"), job.filter_reason || "")] : []),
    el("p", "job-snippet", job.jd_snippet || "暂无岗位介绍"),
    el("div", "job-foot", el("small", "", timestamp(job.earliest_pub_at || job.first_seen_at) + " · " + statusLabels[job.status]),
      el("div", "actions", starButton(job), wantButton(job))));
  card.dataset.job = id;
  card.addEventListener("click", event => {
    if (!event.target.closest("button")) selectJob(id, {open: true});
  });
  return card;
}
function renderFilters() {
  const control = byId("city");
  const current = control.value;
  const cities = new Set(state.jobs.flatMap(job => (job.city || "").split(/[,，]/).map(value => value.trim()).filter(Boolean)));
  control.replaceChildren(option("", "全部城市"), ...Array.from(cities).sort().map(value => option(value)));
  control.value = cities.has(current) ? current : "";
  const trackControl = byId("track");
  const track = trackControl.value;
  const tracks = new Map((summary?.track_options || []).map(item => [item.id, item.name]));
  for (const job of state.jobs) {
    if (job.matched_track && !tracks.has(job.matched_track)) tracks.set(job.matched_track, job.matched_track);
  }
  trackControl.replaceChildren(option("", "全部赛道"), ...Array.from(tracks, ([id, name]) => option(id, name)));
  trackControl.value = tracks.has(track) ? track : "";
}
function renderJobs({reload = false, changedIds} = {}) {
  const query = byId("query").value.trim().toLowerCase();
  const route = byId("channel").value;
  const city = byId("city").value;
  const track = byId("track").value;
  const order = byId("sort").value;
  const archived = byId("archived").checked;
  visibleJobs = state.jobs.filter(job =>
    (archived ? ["ignored", "expired"].includes(job.status) : job.status === (mode === "discover" ? "candidate" : "queued"))
    && (!platform || job.source_platform === platform) && (!route || job.delivery_route === route)
    && (!track || job.matched_track === track)
    && (job.status !== "candidate" || job.admitted !== 0 || byId("show-filtered").checked)
    && (!city || (job.city || "").split(/[,，]/).some(value => value.trim() === city))
    && (!query || [job.company_name, job.job_title, job.city, job.ai_brief, job.matched_track,
      job.jd_snippet, job.clean_full_jd].filter(Boolean).join(" ").toLowerCase().includes(query)));
  if (order !== "rank") {
    const date = job => Date.parse((order === "newest" && job.earliest_pub_at) || job.first_seen_at);
    visibleJobs.sort((a, b) => date(b) - date(a));
  }
  byId("job-result").textContent = mode === "shortlist"
    ? `已选 ${shortlistCount()} 个想投岗位` : `共筛选出 ${visibleJobs.length} 个岗位`;
  byId("shortlist-count").textContent = shortlistCount();
  byId("discover-count").textContent = state.jobs.filter(job => job.status === "candidate" && job.admitted !== 0).length;
  byId("prepare-copy").disabled = !shortlistCount();
  byId("bulk-queue").disabled = archived || !visibleJobs.some(job => job.admitted !== 0);
  renderFilterFunnel(archived, Boolean(query || route || city || track || platform));
  const list = byId("job-list");
  if (!changedIds || !visibleJobs.length) {
    list.replaceChildren(...(visibleJobs.length ? visibleJobs.map(jobCard) : [emptyJobs()]));
  } else {
    const changed = new Set(changedIds);
    const existing = new Map(Array.from(list.children, card => [card.dataset.job, card]));
    const ids = new Set(visibleJobs.map(job => job.opportunity_id));
    for (const [id, card] of existing) {
      if (!ids.has(id) || changed.has(id)) {
        card.remove();
        existing.delete(id);
      }
    }
    visibleJobs.forEach((job, index) => {
      if (!existing.has(job.opportunity_id)) list.insertBefore(jobCard(job), list.children[index] || null);
    });
  }
  const selected = visibleJobs.find(row => row.opportunity_id === selectedJob);
  const job = selected || (!changedIds ? visibleJobs[0] : undefined);
  selectJob(job?.opportunity_id, {reload});
}

function renderFilterFunnel(archived, filtered) {
  const panel = byId("filter-funnel");
  const funnel = state.filterFunnel || summary?.filter_funnel;
  panel.hidden = mode !== "discover" || archived || !funnel?.filtered_out_count || (visibleJobs.length && !filtered);
  if (panel.hidden) return;
  const reasons = funnel.top_reasons.slice(0, 3).map(item => `${item.reason}（${item.count}）`).join(" · ");
  panel.replaceChildren(el("strong", "", `求职条件已筛除 ${funnel.filtered_out_count} 个岗位`),
    el("p", "", reasons),
    ...(summary?.ego_browser_installed === false ? [el("p", "", "浏览器组件尚未安装，部分官网岗位暂时无法采集。")] : []),
    ...(!byId("show-filtered").checked ? [button("查看已筛除岗位", () => byId("show-filtered").click())] : []),
    promptDrawer({items: [{title: "检查筛除原因", prompt: "请帮我检查工作台岗位的筛除原因，并和我确认是否要调整求职条件。"}]}));
}

function emptyJobs() {
  if (!state.jobs.length) {
    const steps = summary?.pipeline_steps || [];
    const profileReady = steps.find(step => step.id === "profile")?.ready;
    const hasIntent = steps.find(step => step.id === "intent")?.exists;
    const replay = button("开始新手引导", event => startTour(event.currentTarget));
    replay.id = "empty-tour-toggle";
    const next = !profileReady ? button("整理个人资料", () => navigate("profile"), "button primary")
      : !hasIntent ? button("聊清求职意向", () => navigate("intent"), "button primary")
        : button("更新岗位", () => setSchedule(true), "button primary");
    return emptyCard("还没有岗位", "整理资料并聊清想找的岗位后，就可以请助手开始搜索。",
      el("div", "actions", replay, next, button("连接邮箱与平台（可选）", event => openAuth(event.currentTarget))));
  }
  if (platform || byId("query").value.trim() || byId("channel").value || byId("city").value || byId("track").value || byId("archived").checked) {
    return emptyCard("暂无符合条件的岗位", "清除当前筛选条件后可以查看更多岗位。",
      button("重置筛选条件", () => {
        for (const id of ["query", "channel", "city", "track"]) byId(id).value = "";
        byId("archived").checked = false;
        byId("sort").value = "rank";
        byId("platform-filters").firstElementChild.click();
        byId("query").focus();
      }));
  }
  return mode === "shortlist"
    ? emptyCard("还没有想投的岗位", "把感兴趣的岗位标为想投，方便请助手一起准备材料。",
      button("前往发现岗位", () => navigate("jobs")))
    : emptyCard("暂无新岗位", "可以请助手按最新意向再更新一次岗位。",
      button("更新岗位", () => setSchedule(true)));
}

async function writeJob(id, control, action) {
  if (writingJobs.has(id)) return;
  writingJobs.add(id);
  try {
    await run(action, control);
  } finally {
    writingJobs.delete(id);
  }
}

function mergeRow(key, patch, insert = false) {
  revisions[key]++;
  const row = state[key].find(item => item.opportunity_id === patch.opportunity_id);
  if (row) Object.assign(row, patch);
  else if (insert) state[key].unshift(patch);
}

function updateJob(result) {
  mergeRow("jobs", result);
  for (const key of ["materials", "applications"]) {
    const row = state[key].find(item => item.opportunity_id === result.opportunity_id);
    if (row) Object.assign(row.opportunity, result);
  }
  if (selectedDetail?.opportunity_id === result.opportunity_id) Object.assign(selectedDetail, result);
}

function manualDeliveryChannel(job, channel) {
  const locks = (summary?.delivery_locks || []).filter(lock => lock.opportunity_id === job.opportunity_id);
  if (locks.some(lock => ["sending", "outcome_unknown"].includes(lock.state))) return "";
  if (locks.length) {
    const candidate = locks[0].channel;
    return locks.every(lock => lock.channel === candidate && ["handoff", "draft_saved", "manual"].includes(lock.state))
      ? candidate : "";
  }
  return ["zhilian", "51job", "liepin", "shixiseng", "other", "manual", "wechat", "dm", "referral_code"].includes(channel)
    ? channel : "";
}

async function markApplied(job, control, channel) {
  const id = job.opportunity_id;
  if (writingJobs.has(id) || !window.confirm("你已经在对应渠道发出或提交这份申请了吗？确认后永久标记为已投。")) return;
  await writeJob(id, control, async () => {
    const result = await api("applications/" + encodeURIComponent(id) + "/mark-applied", "POST", {applied_channel: channel});
    const material = state.materials.find(row => row.opportunity_id === id);
    const opportunity = {...job, user_note: "", status: "applied"};
    updateJob({opportunity_id: id, status: opportunity.status});
    mergeRow("applications", {...result, opportunity, material}, true);
    revisions.materials++;
    state.materials = state.materials.filter(row => row.opportunity_id !== id);
    unsavedMaterials.delete(id);
    if (tab === "jobs") renderJobs({changedIds: [id]});
    else if (tab === "prepare") renderReview();
    else if (tab === "deliver") {
      try {
        await refreshView("deliver");
      } finally {
        renderLedger();
      }
    }
    syncAfterSave("已加入投递记录");
  });
}

function renderJobDetail(job, complete = false) {
  const body = byId("detail-body");
  const archived = ["ignored", "expired"].includes(job.status);
  const status = jobMutation(job, archived ? "恢复" : "忽略", "status", {status: archived ? "candidate" : "ignored"});
  const actions = el("div", "actions detail-actions", ...(!archived ? [wantButton(job)] : []), starButton(job), status);
  const manualChannel = manualDeliveryChannel(job, job.channel_type ? job.material?.channel_type || job.channel_type : "other");
  if (job.status === "queued" && manualChannel) actions.append(button("标记为已投",
    event => markApplied(job, event.currentTarget, manualChannel)));
  const sameCompany = summary?.company_active_counts?.[job.company_norm] || 0;
  if (sameCompany) actions.append(badge(`同公司有 ${sameCompany} 份进行中的申请`, "warm"));
  const header = el("header", "job-detail-header",
    el("div", "job-heading", el("h2", "", job.job_title), el("span", "salary-tag", job.salary_text || "")),
    metadata(job, true), actions);
  body.replaceChildren(header);
  if (job.ai_brief) body.append(el("section", "match-card", el("div", "heading-line",
    el("h3", "", "💡 为什么值得看"), fitStars(job.ai_fit_level)), el("p", "", job.ai_brief)));
  if (!complete) {
    body.append(el("p", "empty", "正在读取完整的岗位介绍…"));
    return;
  }
  const sections = (job.jd_sections || []).map(section => ({...section,
    lines: section.lines.map(line => line.trim().replace(/^(?:[•●▪·]\s*|[*–—-]\s+)+/, "")).filter(Boolean),
  })).filter(section => section.lines.length);
  body.append(el("div", "jd-sections", ...(sections.length ? sections.map(section => el("section", "",
    el("h3", "jd-section-title", section.title),
    el("ul", "", ...section.lines.map(line => el("li", "jd-line", line))),
  )) : [el("p", "empty", "这条岗位暂时没有详细介绍。")])));
  const notes = el("textarea");
  notes.rows = 3;
  notes.value = unsavedNotes.get(job.opportunity_id) ?? job.user_note ?? "";
  notes.placeholder = "记下感兴趣的内容，或留个提醒。";
  notes.addEventListener("input", () => unsavedNotes.set(job.opportunity_id, notes.value));
  const feedback = el("span", "muted");
  feedback.setAttribute("role", "status");
  const save = button("保存备注", event => writeJob(job.opportunity_id, event.currentTarget, async () => {
    const note = notes.value;
    const result = await api(jobPath(job.opportunity_id) + "/note", "POST", {note});
    updateJob(result);
    if (unsavedNotes.get(job.opportunity_id) === note) unsavedNotes.delete(job.opportunity_id);
    feedback.textContent = "备注已保存";
    syncAfterSave();
  }));
  body.append(el("section", "notes card", el("label", "", el("strong", "", "📝 我的备注"), notes),
    el("div", "actions", save, feedback)));
}
function selectJob(id, {open = false, scroll = false, reload = false} = {}) {
  const previous = selectedJob;
  selectedJob = id;
  if (open && id) {
    split.classList.add("show-detail");
    if (matchMedia("(max-width: 959px)").matches) byId("back-to-list").focus({preventScroll: true});
  }
  for (const card of byId("job-list").children) {
    if (!card.dataset.job) continue;
    const chosen = card.dataset.job === id;
    card.classList.toggle("is-selected", chosen);
    const title = card.querySelector(".job-title");
    if (chosen) {
      title.setAttribute("aria-current", "true");
      if (scroll) card.scrollIntoView({block: "nearest", behavior:
        matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"});
    } else title.removeAttribute("aria-current");
  }
  if (id && previous === id && !reload) return;
  detailController?.abort();
  if (previous !== id) {
    selectedDetail = undefined;
    pane.scrollTop = 0;
  }
  const job = visibleJobs.find(row => row.opportunity_id === id);
  if (!job) {
    if (split.classList.contains("show-detail")) byId("query").focus();
    split.classList.remove("show-detail");
    const message = visibleJobs.length ? "选择岗位查看详细介绍。" : "当前没有岗位可以查看。";
    byId("detail-body").replaceChildren(el("p", "empty", message));
    return;
  }
  if (!selectedDetail) renderJobDetail(job);
  loadDetail(id);
}

async function loadDetail(id) {
  const controller = new AbortController();
  detailController = controller;
  try {
    const detail = await api(jobPath(id), "GET", undefined, {signal: controller.signal});
    if (controller.signal.aborted || id !== selectedJob) return;
    const job = state.jobs.find(row => row.opportunity_id === id);
    if (job) {
      detail.status = job.status;
      detail.is_starred = job.is_starred;
      detail.user_note = job.user_note;
      job.clean_full_jd = detail.clean_full_jd;
    }
    selectedDetail = detail;
    renderJobDetail(detail, true);
  } catch (error) {
    if (controller.signal.aborted || id !== selectedJob || selectedDetail) return;
    byId("detail-body").lastElementChild.replaceWith(el("div", "empty", error.message + " ",
      button("重试", () => selectJob(id, {reload: true}))));
  } finally {
    if (detailController === controller) detailController = undefined;
  }
}


const platformLabels = {xhs: "小红书", boss: "BOSS直聘", shixiseng: "实习僧", official: "公司官网"};
const channels = {
  email: "邮箱直投", boss: "BOSS沟通", portal: "官网网申", zhilian: "智联招聘",
  "51job": "前程无忧", liepin: "猎聘", shixiseng: "实习僧",
};
const channelLabel = value => channels[value] || "其他方式";
const channelTone = value => ["email", "boss", "portal"].includes(value) ? "ch-" + value : "";
const channelBadge = (value, label) => badge(label || channelLabel(value), channelTone(value));
const dates = new Intl.DateTimeFormat("en-GB", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
function timestamp(value, fallback = "暂无日期") {
  const date = new Date(value);
  if (!value || !Number.isFinite(date.getTime())) return fallback;
  const parts = Object.fromEntries(dates.formatToParts(date).map(part => [part.type, part.value]));
  return parts.month + "/" + parts.day + " " + parts.hour + ":" + parts.minute;
}

const views = {profile: "个人资料", intent: "求职意向", jobs: "岗位", prepare: "材料与审阅", deliver: "投递与记录"};
const statusLabels = {candidate: "可投", queued: "已标为想投", ignored: "已忽略", expired: "已过期"};
const typeLabels = {internship: "实习", intern: "实习", full_time: "全职", part_time: "兼职",
  contract: "合同制", campus: "校招", social: "社招"};
const split = document.querySelector(".jobs-split");
const pane = document.querySelector(".job-detail-pane");
const overviewData = {};
const overviewRequests = {};
let tab;
let mode = "discover";
let summary;
const state = {jobs: [], materials: [], applications: []};
const loadedViews = new Set();
const viewRequests = {};
const dataRequests = {};
const revisions = {jobs: 0, materials: 0, applications: 0};
const writingJobs = new Set();
let selectedMaterial;
let reviewSaving = false;
let refreshInFlight;
let refreshQueued = false;
let summaryInFlight;
let summaryQueued = false;
let selectedJob;
let detailController;
let selectedDetail;
let platform = "";
let visibleJobs = [];
const unsavedMaterials = new Map();
const unsavedNotes = new Map();
// Keep the existing summary response key out of the user-facing vocabulary.
const adoptionHintKey = ["auto", "pipeline", "hint"].join("_");
const shortlistCount = () => loadedViews.has("jobs")
  ? state.jobs.filter(job => job.status === "queued").length : summary?.counts?.queued ?? 0;

const prepareGuide = "助手结合个人资料和岗位要求，准备单页简历和投递文案，官网岗位也会先检查要填的字段。材料完成后在「材料与审阅」核对。";
const prepareExamples = [
  {title: "先试 1 个岗位看看效果",
    prompt: "从我标为想投的岗位里挑一个最匹配的，告诉我你选了哪个，准备一份定制单页简历和投递文案，放到「材料与审阅」等我核对。"},
  {title: "为全部想投岗位准备材料",
    prompt: "给工作台里所有想投岗位准备定制单页简历和投递文案，先检查官网岗需要填哪些字段，做好后放到「材料与审阅」等我逐份核对。"},
];
const deliverTemplate = {
  title: "请助手生成投递核对表",
  prompt: "如果已有材料通过审阅，请先给我看本批投递核对表，按渠道列出公司、岗位、收件地址或链接，以及全部附件名和大小，并检查邮箱格式。等我明确确认后再按设置协助投递并保存证明，官网留给我亲手提交。",
};

const copiedMessage = "已复制参考说法，可直接发给助手或改成你自己的话";
const drawerNote = "以下只是参考例子，直接用你自己的话跟助手聊同样有效（支持 WorkBuddy、Antigravity、Claude Code、Codex 或 Cursor）。";
const skillsNote = "✨ 项目已内置 6 项求职技能，可在 WorkBuddy、Antigravity、Claude Code、Codex 或 Cursor 里直接用自然语言调用。";
const optionalExamples = "💬 不知道怎么开口？看看参考说法（可选）";

function promptCard({title, prompt, hint}) {
  const preview = el("pre", "prompt-preview prompt-code", el("code", "", prompt));
  const fallback = el("textarea", "prompt-preview");
  fallback.readOnly = true;
  fallback.value = prompt;
  fallback.rows = 5;
  fallback.hidden = true;
  fallback.setAttribute("aria-label", "参考说法");
  const copy = button("复制发给助手", async () => {
    copy.disabled = true;
    try {
      await navigator.clipboard.writeText(copy.dataset.copyText);
      notice(copiedMessage);
    } catch {
      if (!copy.closest("[hidden]")) {
        preview.hidden = true;
        fallback.hidden = false;
        fallback.focus();
        fallback.select();
        notice("已选中参考说法，可手动复制");
      }
    } finally {
      copy.disabled = false;
    }
  }, "button picked prompt-copy");
  copy.dataset.copyText = prompt;
  return el(title ? "section" : "div", "prompt-card", ...(title ? [el("h3", "", title)] : []), preview, fallback,
    ...(hint ? [el("p", "prompt-hint", hint)] : []), copy);
}

let drawerSequence = 0;
function promptDrawer({toggleLabel = optionalExamples, leadNote = drawerNote, items, defaultOpen = false}) {
  const body = el("div", "prompt-drawer-body", el("p", "prompt-hint", leadNote));
  body.append(el("p", "prompt-hint", "复制后粘贴到本机 AI 助手对话框发送。"));
  body.id = "prompt-drawer-" + (++drawerSequence);
  body.hidden = !defaultOpen;
  const toggle = button(toggleLabel, () => {
    body.hidden = !body.hidden;
    toggle.setAttribute("aria-expanded", String(!body.hidden));
    if (!body.hidden && !body.querySelector(".prompt-card")) renderExamples();
  }, "button prompt-drawer-toggle");
  toggle.setAttribute("aria-expanded", String(defaultOpen));
  toggle.setAttribute("aria-controls", body.id);
  function renderExamples() {
    if (items.length === 1) {
      body.append(promptCard(items[0]));
      return;
    }
    const choices = el("div", "drawer-choices");
    choices.setAttribute("role", "group");
    choices.setAttribute("aria-label", "参考场景");
    const panel = el("div");
    const controls = items.map((item, index) => button(item.title, () => pick(index)));
    function pick(index) {
      controls.forEach((control, i) => control.setAttribute("aria-pressed", String(i === index)));
      panel.replaceChildren(promptCard({...items[index], title: ""}));
    }
    choices.append(...controls);
    body.append(choices, panel);
    pick(0);
  }
  if (defaultOpen) renderExamples();
  return el("div", "prompt-drawer", toggle, body);
}

function emptyCard(title, description, ...contents) {
  return el("section", "card empty-state", el("h2", "", title), el("p", "muted", description),
    ...contents);
}

const svgNamespace = "http://www.w3.org/2000/svg";
function svg(tag, attributes, ...children) {
  const node = document.createElementNS(svgNamespace, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  node.append(...children);
  return node;
}
function flowLane(name, box, edges) {
  return svg("svg", {class: "flow-lane lane-" + name, viewBox: box, preserveAspectRatio: "none", "aria-hidden": "true"},
    ...edges.map(([from, to, path, tip]) => {
      const bypass = name === "bypass";
      return svg("g", {class: "flow-edge" + (tab === from || tab === to ? " is-lit" : "") + (bypass ? " is-bypass" : "")},
        svg("path", {class: "flow-track", d: path}),
        svg("path", {class: "flow-dash", d: path}),
        svg("path", {class: "flow-tip", d: tip}),
        svg("circle", {class: "flow-dot", r: 2.6}, svg("animateMotion", {path, dur: bypass ? "5s" : "2.7s", repeatCount: "indefinite"})));
    }));
}

const flowIcons = {
  profile: "M 12 11a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z M 5 20v-2a4 4 0 0 1 4-4h6a4 4 0 0 1 4 4v2",
  intent: "M 12 3a9 9 0 1 0 9 9 M 12 7a5 5 0 1 0 5 5 M 12 12l8-8 M 17 4h3v3",
  jobs: "M 4 7h16v12H4z M 9 7V4h6v3 M 4 12a19 19 0 0 0 16 0 M 12 12v3",
  prepare: "M 6 3h8l4 4v14H6z M 14 3v5h4 M 9 14l2 2 4-4",
  deliver: "M 3 10l18-6-6 16-4-6-8-4Z M 11 14l10-10",
};
const flowSteps = {jobs: "01", prepare: "02", deliver: "03"};

function flowButton(id, compact) {
  const stats = summary?.pipeline_steps?.find(step => step.id === id) || {};
  const counts = summary?.counts || {};
  const found = stats.candidate_count ?? counts.candidate ?? 0;
  const wanted = stats.queued_count ?? counts.queued ?? 0;
  const drafts = stats.draft_count ?? counts.materials_draft ?? 0;
  const approved = stats.approved_count ?? counts.materials_approved ?? 0;
  const applied = stats.count ?? counts.applied ?? 0;
  const ready = id === "profile" ? stats.ready ?? overviewData.profile?.ready : stats.exists ?? overviewData.intent?.exists;
  const changed = id === "intent" && ready && intentChanged();
  const knowledge = id === "profile" || id === "intent";
  const count = {profile: stats.count, intent: stats.count, jobs: found + wanted, prepare: drafts + approved, deliver: applied}[id];
  const node = button("", () => navigate(id, id === "jobs" && tab === "jobs" ? mode : "discover"),
    (compact ? "flow-pill " : "flow-node ") + "flow-" + id);
  node.dataset.flow = id;
  if (id === tab) node.setAttribute("aria-current", "step");
  const icon = svg("svg", {class: "flow-icon", viewBox: "0 0 24 24", width: 16, height: 16, "aria-hidden": "true"},
    svg("path", {d: flowIcons[id]}));
  const title = el("span", "flow-title", icon, el("strong", "", views[id]),
    ...(knowledge ? [el("span", "ready-dot" + (ready ? " is-ready" : ""))] : []),
    ...(changed ? [el("span", "alert-dot")] : []));
  node.append(title);
  if (!compact && !knowledge) {
    const index = el("span", "flow-index", flowSteps[id]);
    index.setAttribute("aria-hidden", "true");
    node.append(index);
  }
  if (compact) {
    if (count != null && (!knowledge || count > 0)) node.append(badge(String(count)));
    if (changed) node.setAttribute("aria-label", views[id] + "，刚更新");
    return node;
  }
  if (knowledge) {
    const subtitle = id === "profile"
      ? (ready ? stats.subtitle || "已建档" : "待建立")
      : (changed ? "意向刚更新" : ready ? stats.subtitle || "已设定" : "待设定");
    node.append(el("small", "", subtitle));
  } else {
    const labels = {
      jobs: ["发现 " + found, "想投 " + wanted],
      prepare: ["待审阅 " + drafts, "已确认 " + approved],
      deliver: ["已投 " + applied],
    };
    node.append(el("span", "flow-metrics", ...labels[id].map((label, index) => badge(label, index ? "mint" : ""))));
  }
  return node;
}

function renderFlow() {
  const diagram = byId("flow-diagram");
  const compact = byId("flow-compact");
  const focused = document.activeElement?.dataset.flow;
  const inCompact = compact.contains(document.activeElement);
  diagram.replaceChildren(...Object.keys(views).map(id => flowButton(id, false)),
    flowLane("merge", "0 0 64 124", [
      ["profile", "jobs", "M 0 28 C 32 28 32 62 63 62", "m57 57 6 5 -6 5"],
      ["intent", "jobs", "M 0 96 C 32 96 32 62 63 62", "m57 57 6 5 -6 5"],
    ]),
    flowLane("prepare", "0 0 64 124", [["jobs", "prepare", "M 0 62 H 63", "m57 57 6 5 -6 5"]]),
    flowLane("deliver", "0 0 64 124", [["prepare", "deliver", "M 0 62 H 63", "m57 57 6 5 -6 5"]]),
    flowLane("bypass", "0 0 360 61", [
      ["profile", "prepare", "M 0 44 C 41 12 100 10 180 10 S 328 13 359 60", "m351 54 8 6 -2 -10"],
    ]),
    el("span", "bypass-label", "直接生成简历与文案"));
  compact.replaceChildren(...Object.keys(views).map(id => flowButton(id, true)));
  if (focused) (inCompact ? compact : diagram).querySelector('[data-flow="' + focused + '"]')?.focus({preventScroll: true});
  if (tour) tour.scrollTarget = true;
  scheduleTourMeasure();
}

const profileTabs = {all: "全部概览", projects: "经历与项目", portrait: "个人画像", resume: "简历底稿", links: "外部链接"};
const assetLabels = ["个人背景画像", "经历与项目索引", "基础简历底稿", "简历证件照"];
const categoryTones = {
  产品作品: "product", 项目作品: "product", "AI 与工具": "ai", 研究与论文: "research",
  校园与实践: "campus", 内容与创作: "campus", 实习经历: "intern",
};
let profileFocus = "all";

function profileMap(profile, pick) {
  const graph = profile.graph || {};
  const positions = [
    [8, 10, "basics", "portrait", "个人画像"], [468, 10, "projects", "projects", "经历与项目"],
    [8, 78, "links", "links", "外部链接"], [468, 78, "resume", "resume", "简历底稿"],
  ];
  const map = svg("svg", {viewBox: "0 0 640 132", class: "profile-map", role: "group", "aria-label": "个人资料脉络图"});
  const paths = ["M 238 58 C 200 58 206 32 172 32", "M 402 58 C 440 58 434 32 468 32",
    "M 238 74 C 200 74 206 100 172 100", "M 402 74 C 440 74 434 100 468 100"];
  map.append(...paths.map(d => svg("path", {d, class: "map-track"})),
    svg("rect", {x: 238, y: 44, width: 164, height: 44, rx: 12, class: "map-center"}),
    svg("text", {x: 320, y: 72, class: "map-center-label"}, graph.center_label || "我的资料库"));
  for (const [x, y, id, focus, label] of positions) {
    const branch = graph.branches?.find(row => row.id === id || row.id === focus);
    const status = branch?.meta || (branch?.ready
      ? (branch.count == null ? "已就绪" : branch.count + " 项") : "待补充");
    const group = svg("g", {class: "map-branch map-" + id + (branch?.ready ? " is-ready" : ""), tabindex: "0",
      role: "button", "aria-label": label + "，" + status, "data-focus": focus},
      svg("rect", {x, y, width: 164, height: 44, rx: 9}),
      svg("text", {x: x + 82, y: y + 18}, label),
      svg("text", {x: x + 82, y: y + 34, class: "map-status"}, status));
    group.addEventListener("click", () => pick(focus, true));
    group.addEventListener("keydown", event => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      pick(focus, true);
    });
    map.append(group);
  }
  return map;
}

function assets(profile) {
  const strip = el("ul", "asset-strip");
  strip.setAttribute("aria-label", "资料就绪情况");
  for (const label of assetLabels) {
    const row = profile.assets?.find(asset => asset.label === label);
    const dot = el("span", "asset-dot" + (row?.ready ? " is-ready" : ""), row?.ready ? "✓" : "");
    dot.setAttribute("aria-hidden", "true");
    const item = el("li", "", dot, label, el("span", "visually-hidden", row?.ready ? "，已就绪" : "，待补充"));
    if (row?.hint) item.title = row.hint;
    strip.append(item);
  }
  return strip;
}

function bullets(values) {
  return el("ul", "text-list", ...values.map(value => el("li", "", value)));
}
function tags(values, tone = "") {
  return el("div", "pills", ...values.map(value => badge(String(value), tone)));
}
function reference(link, tile = false) {
  const kind = {repo: "仓库", repository: "仓库", github: "仓库", local: "本地目录", local_path: "本地目录",
    directory: "本地目录", folder: "本地目录", path: "本地目录", doc: "文档", document: "文档"}[link.kind] || "网页";
  const label = !link.label || link.label === kind ? link.target || kind : link.label;
  const target = externalLink(link.target, label) || el("span", "reference-text", label);
  if (link.target) target.title = link.target;
  return el(tile ? "li" : "span", tile ? "link-tile" : "reference", badge(kind), target,
    ...(tile && link.from_project ? [el("small", "", link.from_project)] : []));
}
function overviewCard(title, ...children) {
  return el("section", "card overview-card", el("h2", "", title), ...children);
}

function profileReadiness() {
  return el("small", "profile-readiness", "网申本机扩展信息：已配 "
    + (summary?.auth_summary?.sensitive_profile_fields_count ?? 0) + " 项，仅存本机");
}

function profileHero(profile) {
  const {name, school, major, graduation, summary, portfolio_url: url} = profile.headline || {};
  const avatar = el("span", "profile-avatar", Array.from(name?.trim() || "我")[0]);
  avatar.setAttribute("aria-hidden", "true");
  const identity = [school, major, graduation].filter(Boolean);
  const portfolio = externalLink(url, "查看作品集 ↗");
  return el("section", "card profile-hero",
    el("div", "profile-identity", avatar, el("div", "", el("h2", "", name || "我的资料"),
      ...(identity.length ? [tags(identity)] : []))),
    ...(summary ? [el("p", "profile-summary", summary)] : []),
    ...(portfolio ? [portfolio] : []), assets(profile), profileReadiness());
}

function projectCard(project) {
  const {title, category, theme, period, featured, summary, highlights, links} = project;
  return el("article", "project-card cat-" + (categoryTones[category] || "default"),
    ...(theme && theme !== category ? [el("small", "project-theme", theme)] : []),
    el("div", "project-head", el("h3", "", title),
      ...(period ? [el("span", "project-period", period)] : [])),
    el("div", "pills", ...(category ? [badge(category, "category-pill")] : []),
      ...(featured ? [badge("核心", "featured-pill")] : [])),
    ...(summary ? [el("p", "project-summary", summary)] : []),
    ...(highlights?.length ? [bullets(highlights)] : []),
    ...(links?.length ? [el("div", "pills", ...links.slice(0, 3).map(link => reference(link)))] : []));
}

function factCard(section) {
  const facts = el("dl", "fact-rows");
  for (const item of section.items || []) {
    const separator = item.search(/[：:]/);
    const label = separator > 0 ? item.slice(0, separator).trim() : "";
    facts.append(label ? el("div", "fact-row", el("dt", "", label), el("dd", "", item.slice(separator + 1).trim()))
      : el("div", "fact-row fact-prose", el("dt", "visually-hidden", "说明"), el("dd", "", item)));
  }
  return el("article", "fact-card", el("h3", "fact-card-head", section.title), facts);
}

function cappedList(rows, limit, createList, expand, collapse) {
  const container = el("div", "capped-list");
  const list = createList(rows.slice(0, limit));
  container.append(list);
  if (rows.length > limit) {
    let expanded = false;
    const toggle = button(expand, () => {
      expanded = !expanded;
      list.replaceChildren(...createList(expanded ? rows : rows.slice(0, limit)).childNodes);
      toggle.textContent = expanded ? collapse : expand;
      toggle.setAttribute("aria-expanded", String(expanded));
      if (!expanded) toggle.focus();
    }, "button quiet reveal-button");
    toggle.setAttribute("aria-expanded", "false");
    container.append(toggle);
  }
  return container;
}

function resumeDocument(resume) {
  const header = el("header", "resume-sheet-header");
  if (resume.header?.name) header.append(el("h3", "", resume.header.name));
  if (resume.header?.meta?.length) header.append(el("p", "muted", resume.header.meta.join(" · ")));
  if (resume.intent) header.append(el("p", "resume-intent", resume.intent));
  const sheet = el("div", "master-resume-sheet");
  if (header.childElementCount) sheet.append(header);
  for (const section of resume.sections || []) {
    const block = el("section", "resume-doc-section", el("h4", "resume-doc-title", section.title));
    for (const entry of section.entries) {
      const row = el("div", "resume-doc-entry");
      if (entry.title || entry.subtitle || entry.period) {
        const identity = el("div", "resume-doc-entry-identity");
        if (entry.title) identity.append(el("strong", "", entry.title));
        if (entry.subtitle) identity.append(el("span", "muted", entry.subtitle));
        row.append(el("div", "resume-doc-entry-head", identity,
          ...(entry.period ? [el("span", "resume-doc-period muted", entry.period)] : [])));
      }
      if (entry.bullets.length) row.append(bullets(entry.bullets));
      block.append(row);
    }
    sheet.append(block);
  }
  return sheet;
}

function masterResumePreview(pdfUrl, pngUrl) {
  if (pngUrl === "/api/profile/master-resume.png") {
    const preview = el("img", "master-resume-img");
    preview.src = pngUrl;
    preview.alt = "简历底稿预览";
    preview.loading = "lazy";
    return el("div", "master-resume-paper-frame", preview);
  }
  const frame = el("iframe", "resume-frame master-resume-pdf-frame");
  frame.title = "简历底稿 PDF";
  frame.loading = "lazy";
  frame.src = pdfUrl;
  return frame;
}

function masterResumeCard(resume) {
  const title = "📄 简历底稿";
  if (!resume?.ready) return overviewCard(title, el("p", "muted", "还没有可预览的简历底稿。可以从旧简历开始，或使用已有的单页 PDF。"),
    promptDrawer({items: [
      {title: "请助手生成底稿", prompt: "请根据我的已核实经历整理一份简历底稿，并同步到工作台。"},
      {title: "使用我已有的 PDF 简历", prompt: "请把我选定的单页 PDF 作为简历底稿，供我在个人资料页查看。"},
    ]}));
  const pdf = resume.pdf_url === "/api/profile/master-resume.pdf";
  const structured = Boolean(resume.sections?.length || resume.header?.name ||
    resume.header?.meta?.length || resume.intent);
  const meta = el("div", "actions resume-meta",
    badge("来源 · " + (pdf ? resume.pdf_label : resume.source_label)),
    badge(resume.has_photo ? "证件照已就绪" : "未添加证件照"),
    badge("更新 · " + timestamp(resume.updated_at, "暂无日期")));
  const bar = el("div", "master-resume-toolbar", meta);
  const view = el("div", "master-resume-view");
  if (pdf) {
    const controls = el("div", "actions master-resume-controls");
    if (structured) {
      const previewButton = button("PDF 预览", () => showView(true), "");
      const textButton = button("结构化文字", () => showView(false), "");
      const switcher = el("div", "mode-switch", previewButton, textButton);
      switcher.setAttribute("role", "group");
      switcher.setAttribute("aria-label", "简历底稿视图");
      controls.append(switcher);
      function showView(preview) {
        previewButton.setAttribute("aria-pressed", String(preview));
        textButton.setAttribute("aria-pressed", String(!preview));
        view.replaceChildren(preview ? masterResumePreview(resume.pdf_url, resume.png_url) : resumeDocument(resume));
      }
      showView(true);
    } else {
      view.append(masterResumePreview(resume.pdf_url, resume.png_url));
    }
    const link = el("a", "master-resume-link", "新标签打开 PDF ↗");
    link.href = resume.pdf_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    controls.append(link);
    bar.append(controls);
  } else if (structured) {
    view.append(resumeDocument(resume));
  }
  const card = overviewCard(title, bar, view);
  if (resume.raw_excerpt) {
    const source = el("pre", "resume-source-pre", resume.raw_excerpt);
    source.hidden = true;
    source.id = "master-resume-source";
    const toggle = button("展开底稿原文", () => {
      source.hidden = !source.hidden;
      toggle.textContent = source.hidden ? "展开底稿原文" : "收起底稿原文";
      toggle.setAttribute("aria-expanded", String(!source.hidden));
    });
    toggle.setAttribute("aria-expanded", "false");
    toggle.setAttribute("aria-controls", source.id);
    card.append(el("div", "resume-source", toggle, source));
  }
  return card;
}

function renderProfile(profile) {
  const root = byId("profile-content");
  const intro = !profile.ready && emptyCard("从已有的经历开始建立资料",
      "有一份旧简历就可以开始，也可以只和助手聊聊你的经历。手头有作品或项目时，指定位置让助手建索引即可。",
      el("div", "card-grid profile-examples",
        el("article", "project-card cat-product", el("h3", "", "理工、产品与数据"),
          el("p", "muted", "旧简历、代码仓库、课程或竞赛项目、技术文档、产品原型")),
        el("article", "project-card cat-campus", el("h3", "", "人文、商科与设计"),
          el("p", "muted", "论文、调研报告、内容作品、活动策划、设计作品集、实习复盘"))),
      assets(profile), profileReadiness());
  const projects = [...(profile.projects || [])].sort((a, b) => Number(Boolean(b.featured)) - Number(Boolean(a.featured)));
  const links = profile.external_links || [];
  const sections = profile.profile_sections || [];
  const controls = el("div", "mode-switch profile-switch");
  controls.setAttribute("role", "group");
  controls.setAttribute("aria-label", "资料范围");
  const results = el("div", "section-stack");
  const map = profileMap(profile, pick);
  for (const [id, label] of Object.entries(profileTabs)) {
    const control = button(label, () => pick(id), "");
    control.dataset.focus = id;
    controls.append(control);
  }
  function pick(focus, moveFocus = false) {
    profileFocus = focus;
    for (const control of controls.children) {
      control.setAttribute("aria-pressed", String(control.dataset.focus === focus));
    }
    for (const branch of map.querySelectorAll("[data-focus]")) {
      branch.setAttribute("aria-pressed", String(focus !== "all" && branch.dataset.focus === focus));
    }
    const content = [];
    if ((focus === "all" && profile.ready) || focus === "projects") {
      content.push(overviewCard("✨ 经历与项目", projects.length
        ? cappedList(projects, focus === "all" ? 6 : projects.length,
          rows => el("div", "card-grid project-grid", ...rows.map(projectCard)),
          "展开其余 " + (projects.length - 6) + " 项经历", "收起部分经历")
        : el("p", "muted", "还没有整理项目或经历。")));
    }
    if ((focus === "all" && profile.ready) || focus === "portrait") {
      content.push(overviewCard("📋 个人画像", sections.length ? el("div", "card-grid", ...sections.map(factCard))
        : el("p", "muted", "还没有整理个人画像。")));
    }
    if (focus === "resume" || (focus === "all" && profile.master_resume?.ready)) {
      content.push(masterResumeCard(profile.master_resume));
    }
    if (focus === "links" || (focus === "all" && links.length)) {
      content.push(overviewCard("🔗 外部链接", links.length
        ? cappedList(links, focus === "all" ? 8 : links.length,
          rows => el("ul", "link-grid", ...rows.map(link => reference(link, true))),
          "展开全部 " + links.length + " 条链接", "收起部分链接")
        : el("p", "muted", "还没有关联外部资料。")));
    }
    results.replaceChildren(...content);
    if (moveFocus) controls.querySelector('[data-focus="' + focus + '"]')?.focus({preventScroll: true});
  }
  const mapCard = overviewCard("🗺️ 资料脉络", map, controls);
  mapCard.classList.add("profile-map-card");
  root.replaceChildren(intro || profileHero(profile), mapCard, results);
  pick(profileFocus);
}

function companion(id, principle, items) {
  const heading = el("h2", "", "⚙️ 工作原理");
  heading.id = id + "-companion-title";
  byId(id + "-companion").replaceChildren(
    el("section", "companion-principle", heading, el("p", "", principle)),
    el("p", "skill-note", skillsNote),
    promptDrawer({items}));
}

function renderCompanions() {
  companion("profile",
    "个人资料是你的求职上下文中心。助手按你指定的范围整理结构化摘要和外部索引，原文件留在原处。写简历和填网申时，助手会自动调用这些资料。",
    [
      {title: "📄 只有一份旧简历",
        prompt: "这是我目前唯一的一份简历。请从它开始梳理我的教育背景、经历和项目，标出需要我补充确认的地方。"},
      {title: "💻 扫描本机目录与作品",
        prompt: "请查看我指定的本机目录和作品链接，挑出能支持求职的内容，整理为摘要和可回查的索引，原文件保留在原处。"},
      {title: "🗣️ 没现成文档，边聊边建",
        prompt: "我手头没有现成文档。请问我几个问题，边聊边整理我的背景、项目和经历，先让我核对再录入。"},
      {title: "🔐 补充网申常用信息（可选）",
        prompt: "我想按需补充网申表单常用信息，请告诉我在本机哪里录入，以及哪些字段值得提前准备。"},
    ]);
  companion("intent",
    "求职意向是助手寻岗和筛选的依据。方向还模糊时，可以先聊经历、兴趣和约束，列出可尝试的方向。确认后再保存，之后可以只调整变化的条件。",
    [
      {title: "🤔 方向还不明确，一起探索",
        prompt: "我还没想好找什么岗位。请结合我的经历、感兴趣的事和近期安排，和我一起探索几个方向，再问我愿意先试哪个。"},
      {title: "🧭 从头聊清完整意向",
        prompt: "请从头和我聊清求职意向，包括岗位方向、城市、到岗时间、筛选底线和更新节奏。整理后先给我确认。"},
      {title: "✏️ 局部微调现有条件",
        prompt: "请先读取我现在的求职意向，问我这次想变更的条件。确认后只改我指定的部分，并告诉我是否要刷新岗位。"},
    ]);
}

function intentItems(value, separator = /\n+/) {
  return (Array.isArray(value) ? value : [value || ""])
    .flatMap(item => String(item).split(separator)).map(item => item.trim()).filter(Boolean);
}
function intentGroup(title, values, tone = "") {
  return el("section", "intent-group", el("h3", "", title), values.length
    ? (tone ? tags(values, tone) : bullets(values)) : el("p", "muted", "暂未设置"));
}

function renderIntent(intent) {
  const root = byId("intent-content");
  if (!intent.exists) {
    root.replaceChildren(emptyCard("先告诉助手你想找什么",
      "从想尝试的方向、城市和到岗安排聊起。把在意的条件写清楚后，助手就能按你的意向查找岗位。"));
    return;
  }
  const {location = {}, focus = {}, boundaries = {}, automation = {}} = intent;
  const changed = intent.changed_since_search;
  const metrics = [
    ["目标城市", intentItems(location.cities).join("、") || "不限", location.remote_ok ? "支持远程" : "现场到岗"],
    ["岗位类型", intentItems(location.employment_types).map(value => typeLabels[value] || value).join("、") || "不限"],
    ["发布时效", boundaries.freshness_max_days > 0 ? "近 " + boundaries.freshness_max_days + " 天" : "不限"],
    ["备材节奏", automation.m3_trigger_label?.includes("自动") ? "高匹配自动备材" : "先挑想投再备材",
      automation.m3_trigger_detail],
  ];
  const hero = el("section", "card intent-hero",
    el("div", "intent-hero-head",
      el("h2", "", intent.intent_name || "我的求职意向"),
      el("span", "update-pill " + (changed ? "is-stale" : "is-fresh"), changed ? "意向有更新 · 建议刷新岗位" : "已生效")),
    el("dl", "intent-metrics", ...metrics.map(([label, value, note]) =>
      el("div", "", el("dt", "", label), el("dd", "", value, ...(note ? [el("small", "", note)] : []))))));
  const tracks = (intent.tracks || []).map(track => {
    const priorities = {1: "主方向", 2: "次方向", primary: "主方向", secondary: "次方向"};
    const priority = priorities[track.priority] || track.priority;
    return el("article", "track-card" + (priority === "主方向" ? " is-primary" : ""),
      el("div", "heading-line", el("h3", "", track.name), ...(priority ? [badge(priority)] : [])),
      ...(track.note ? [el("p", "muted", track.note)] : []),
      ...(track.keywords?.length ? [tags(track.keywords)] : []));
  });
  const roleLines = intentItems(focus.target_roles);
  const roles = intentItems(focus.target_roles, /[、，,；\n]+/);
  const proseRoles = roleLines.some(line => /[。；]/.test(line)) || roles.some(role => role.length > 16);
  const companies = intentItems(focus.priority_companies, /[、，,；。\n]+/);
  const salary = [
    boundaries.daily_salary_min > 0 && boundaries.daily_salary_min + " 元/天",
    boundaries.monthly_salary_min > 0 && boundaries.monthly_salary_min + " K/月",
  ].filter(Boolean).join(" · ");
  const outsourcing = typeof boundaries.filter_outsourcing === "string" ? boundaries.filter_outsourcing
    : boundaries.filter_outsourcing ? "过滤外包" : "保留外包岗位";
  const rules = [
    ["薪资底线", salary || "不限"], ["外包策略", outsourcing],
    ["岗位语言", intentItems(boundaries.languages).join("、") || "不限"],
  ];
  const coverage = Object.entries(platformLabels).map(([id, label]) => {
    const channel = automation.channels?.find(row => row.id === id);
    const enabled = channel?.enabled;
    return el("article", "platform-tile platform-tile-" + id + (enabled ? " is-enabled" : ""),
      el("h3", "", el("span", "coverage-dot"), channel?.label || label),
      badge(enabled ? "已启用" : enabled === false ? "已关闭" : "未设置", enabled ? "mint" : ""),
      el("small", "", channel?.status || "暂未更新"));
  });
  const routes = (automation.delivery || []).map(row =>
    el("li", "", el("strong", "", row.label), ...(row.mode_label ? [el("span", "strategy-pill", row.mode_label)] : [])));
  root.replaceChildren(hero,
    overviewCard("🎯 目标方向与重点公司",
      ...(tracks.length ? [el("div", "track-grid", ...tracks)] : []),
      proseRoles ? el("section", "intent-group role-callout", el("h3", "", "目标岗位定位"),
        ...roleLines.map(line => el("p", "", line))) : intentGroup("目标岗位定位", roles, "mint"),
      intentGroup("优先关注公司", companies, "company-chip")),
    overviewCard("⚖️ 筛选重点与过滤底线",
      el("div", "intent-split",
        el("section", "intent-column", el("h3", "split-title", "筛选重点与条件"),
          intentGroup("筛选重点与排除项", intentItems(focus.focus_and_exclusions)),
          intentGroup("硬性条件", intentItems(focus.hard_eligibility)),
          intentGroup("优先加分项", intentItems(focus.preferences))),
        el("section", "intent-column intent-exclusions", el("h3", "split-title", "过滤底线与排除词"),
          el("dl", "rule-list", ...rules.map(([label, value]) =>
            el("div", "rule-badge", el("dt", "", label), el("dd", "", value)))),
          intentGroup("排除关键词", intentItems(boundaries.excluded_title_keywords), "exclude-chip"),
          intentGroup("屏蔽公司", intentItems(boundaries.blocked_companies), "exclude-chip")))),
    overviewCard("🌐 覆盖平台与投递方式", el("div", "platform-grid", ...coverage),
      ...(routes.length ? [el("ul", "delivery-list", ...routes)] : [])));
}

async function loadOverview(view) {
  if (overviewRequests[view]) return overviewRequests[view];
  const root = byId(view + "-content");
  const render = view === "profile" ? renderProfile : renderIntent;
  overviewRequests[view] = (async () => {
    if (!overviewData[view]) {
      root.setAttribute("aria-busy", "true");
      root.replaceChildren(el("p", "empty", "正在读取…"));
    }
    try {
      const data = await api(view);
      overviewData[view] = data;
      render(data);
      renderFlow();
      if (view === "intent") renderSchedule(data.changed_since_search);
    } catch {
      if (!overviewData[view]) root.replaceChildren(emptyCard("暂时无法读取" + views[view],
        "可以稍后重试。", button("重新读取", () => loadOverview(view))));
    } finally {
      root.setAttribute("aria-busy", "false");
      delete overviewRequests[view];
    }
  })();
  return overviewRequests[view];
}

const dispatchChannels = {
  email: {title: "📧 邮箱直投", mode: "存草稿",
    guide: "助手先核验收件地址与附件。你确认批次后，按设置发送或保存草稿。",
    prompt: "请列出所有已通过审阅的邮箱岗位核对表，包括公司、岗位、收件邮箱、主题和全部附件的名称与大小，并检查收件邮箱格式。等我明确确认后再按设置发送或存草稿，并保留回执。"},
  boss: {title: "💬 BOSS 沟通", mode: "预填开场白",
    guide: "助手先汇总岗位和开场白。你确认批次后，按设置预填或发送。",
    prompt: "请列出已通过审阅的 BOSS 岗位、公司、岗位链接及开场白，等我明确确认后再按我的配置协助处理，成功发送后保存聊天截图。"},
  portal: {title: "🏢 官网网申", mode: "填表后由你提交",
    guide: "你确认批次后，助手上传简历并填写表单，停在提交前由你核对并提交。",
    prompt: "请列出已通过审阅的官网岗位、公司、投递链接及附件名和大小，等我明确确认后再上传简历、补填表单并截图，停在提交前由我核对并亲手提交。"},
};
let ledgerChannel = "";

function renderLedger() {
  const panel = byId("deliver-ready");
  const locked = new Map();
  const priorities = {sending: 3, outcome_unknown: 2, handoff: 1, draft_saved: 1, manual: 1};
  for (const lock of summary?.delivery_locks || []) {
    if ((priorities[lock.state] || 0) > (priorities[locked.get(lock.opportunity_id)?.state] || 0)) {
      locked.set(lock.opportunity_id, lock);
    }
  }
  const ready = state.materials.filter(row => row.review_status === "approved"
    && !locked.has(row.opportunity_id) && row.opportunity.delivery_route);
  const pending = new Map(state.materials.map(row => [row.opportunity_id, row.opportunity]));
  for (const job of state.manualJobs || []) pending.set(job.opportunity_id, job);
  for (const lock of locked.values()) {
    if (!pending.has(lock.opportunity_id)) pending.set(lock.opportunity_id, lock);
  }
  const jobs = Array.from(pending.values()).flatMap(job => {
    const id = job.opportunity_id;
    const lock = locked.get(id);
    const material = state.materials.find(row => row.opportunity_id === id);
    const channel = manualDeliveryChannel(job, job.channel_type ? material?.channel_type || job.channel_type : "other");
    const label = [job.company_name, job.job_title].filter(Boolean).join(" · ") || id;
    if (lock?.state === "outcome_unknown") return el("article", "fact-card",
      el("h3", "", label), el("p", "", "发送结果待核对。请先核查渠道记录，再让助手对账。"),
      promptDrawer({items: [{title: "核对投递结果",
        prompt: `请与我核对「${label}」（${id}）的投递记录。确认结果后，使用 m4 reconcile 对账。`}]}));
    if (lock?.state === "sending") return el("article", "fact-card",
      el("h3", "", label), el("p", "", "自动发送进行中，请等待批次结束。"));
    if (!channel || state.applications.some(row => row.opportunity_id === id)) return [];
    return el("article", "fact-card", el("h3", "", label),
      el("p", "", (lock?.state === "draft_saved" ? "草稿已保存。请先在邮箱发送。" : "请先在对应渠道发送或提交。")
        + "确认后会永久标记为已投。"),
      button("我已发送或提交", event => markApplied(job, event.currentTarget, channel)));
  });
  panel.hidden = !ready.length && !jobs.length;
  if (ready.length || jobs.length) {
    const settings = summary?.channels || [];
    const modes = {draft_only: "存草稿", prefill_only: "预填开场白", fill_and_pause: "填表后由你提交",
      auto_send: "确认后发送"};
    const cards = Object.entries(dispatchChannels).flatMap(([id, channel]) => {
      const count = ready.filter(row => row.channel_type === id).length;
      if (!count) return [];
      const configured = (Array.isArray(settings) ? settings.find(row => (row.id || row.channel) === id) : settings[id])
        || overviewData.intent?.automation?.delivery?.find(row => row.id === id);
      const mode = configured?.mode_label || modes[configured?.mode || configured]
        || modes[summary?.workflow?.delivery?.[id + "_mode"]] || channel.mode;
      return el("article", "card dispatch-channel " + channelTone(id),
        el("div", "heading-line", el("h3", "", channel.title), badge(`已通过 ${count} 份`, "st-approved")),
        el("p", "muted", mode + "。 " + channel.guide),
        promptDrawer({toggleLabel: "查看参考说法", items: [{title: "请助手核对这批岗位", prompt: channel.prompt}]}));
    });
    panel.replaceChildren(...(ready.length ? [el("div", "dispatch-grid", ...cards),
      promptDrawer({toggleLabel: "查看全部渠道的核对说法", items: [deliverTemplate]})] : []),
      ...(jobs.length ? [el("div", "card-grid delivery-followups", ...jobs)] : []));
  } else {
    panel.replaceChildren();
  }
  const stage = byId("deliver-stage");
  const current = stage.value;
  const stages = new Set([...applicationStages, ...state.applications.map(row => row.stage_note).filter(Boolean)]);
  stage.replaceChildren(option("", "全部进展"), ...Array.from(stages, value => option(value)));
  stage.value = stages.has(current) ? current : "";
  renderLedgerList();
}

function renderLedgerList() {
  const ledger = byId("ledger-list");
  byId("deliver-filters").hidden = !state.applications.length;
  const stage = byId("deliver-stage").value;
  const query = byId("deliver-company").value.trim().toLowerCase();
  const rows = state.applications.filter(row => (!ledgerChannel || row.applied_channel === ledgerChannel)
    && (!stage || (row.stage_note || "已投") === stage)
    && (!query || row.opportunity.company_name.toLowerCase().includes(query)));
  if (rows.length) ledger.replaceChildren(...rows.map(ledgerEntry));
  else if (state.applications.length) ledger.replaceChildren(emptyCard("没有符合条件的投递记录", "试试其他渠道、进展或公司名称。"));
  else ledger.replaceChildren(emptyCard("还没有投递记录",
    "先通过材料审阅，再核对清单并确认本批投递。官网表单会停在提交前，由你本人核对并提交。",
    button("前往材料与审阅", () => navigate("prepare"), "button primary")));
}

function setSchedule(open, restoreFocus = false) {
  byId("schedule-panel").hidden = !open;
  byId("schedule-toggle").setAttribute("aria-expanded", String(open));
  if (open) byId("schedule-close").focus({preventScroll: true});
  else if (restoreFocus) byId("schedule-toggle").focus({preventScroll: true});
}
function intentChanged() {
  const intentStep = summary?.pipeline_steps?.find(row => row.id === "intent") || {};
  return intentStep.exists !== false && Boolean(intentStep.alert ?? overviewData.intent?.changed_since_search);
}
function renderSchedule(changed = intentChanged()) {
  const lastUpdate = byId("last-update");
  const time = timestamp(summary?.last_full_run_at, "");
  const fresh = Boolean(time && !changed);
  lastUpdate.textContent = time ? "上次更新 " + time : "尚未更新";
  lastUpdate.classList.toggle("is-fresh", fresh);
  lastUpdate.classList.toggle("is-stale", !fresh);
  byId("schedule-alert").hidden = !changed;
  byId("schedule-message").hidden = !changed;
  const reports = summary?.platform_health || [];
  byId("platform-health").replaceChildren(...Object.entries(platformLabels).map(([id, label]) => {
    const report = reports.find(row => row.platform === id);
    const labels = {success: "正常", partial: "部分更新", login_required: "需登录",
      needs_login: "需登录", auth_expired: "需登录", paused_risk: "暂缓更新", cooldown: "冷却中", running: "更新中", failed: "更新失败", blocked: "暂缓更新"};
    const status = Date.parse(report?.cooldown_until) > Date.now() || report?.cooldown
      ? "冷却中" : report?.latest_run ? labels[report.latest_run.status] || "暂未更新" : "待首次更新";
    return badge(label + " · " + status, "platform-" + id);
  }));
}
function setInlinePrompt(panelId, triggerId, open, restoreFocus = false) {
  const trigger = byId(triggerId);
  byId(panelId).hidden = !open;
  trigger.setAttribute("aria-expanded", String(open));
  if (restoreFocus) trigger.focus({preventScroll: true});
}

function showPrepare(open, restoreFocus = false) {
  setInlinePrompt("prepare-confirmation", "prepare-copy", open, restoreFocus);
}

function dismissibleGuide(title, label, close, guidance, items) {
  const closeButton = button("×", close, "icon-button");
  closeButton.setAttribute("aria-label", label);
  return el("div", "prompt-panel",
    el("div", "panel-header", el("h3", "", title), closeButton),
    el("p", "muted", guidance), promptDrawer({items}));
}

function renderJobControls() {
  byId("mode-discover").setAttribute("aria-pressed", String(mode === "discover"));
  byId("mode-shortlist").setAttribute("aria-pressed", String(mode === "shortlist"));
  byId("discover-count").textContent = loadedViews.has("jobs")
    ? state.jobs.filter(job => job.status === "candidate" && job.admitted !== 0).length : summary?.counts?.candidate ?? 0;
  byId("shortlist-count").textContent = shortlistCount();
  byId("bulk-queue").hidden = mode !== "discover";
  byId("show-filtered").closest("label").hidden = mode !== "discover";
  byId("prepare-copy").hidden = mode !== "shortlist";
  if (!shortlistCount()) showPrepare(false);
  byId("auto-hint").hidden = mode !== "shortlist" || !summary?.[adoptionHintKey]?.show;
  renderSchedule();
}

function activate(view, nextMode, focusHeading = false) {
  if (view === tab && (view !== "jobs" || nextMode === mode)) return;
  const previous = tab;
  showPrepare(false);
  closeReviewPanels();
  setSchedule(false);
  tab = view;
  if (view === "jobs") mode = nextMode;
  for (const id of Object.keys(views)) byId(id + "-view").hidden = id !== view;
  if (view === "jobs") {
    byId("archived").checked = false;
    split.classList.remove("show-detail");
    renderJobControls();
    if (loadedViews.has(view)) renderJobs();
  } else if (loadedViews.has(view)) {
    if (view === "prepare") renderReview();
    else if (view === "deliver") renderLedger();
  }
  if (previous !== view) {
    if (view !== "jobs") {
      detailController?.abort();
      if (!selectedDetail) selectedJob = undefined;
    }
    if (!previous) run(refresh);
    else if (!tour || !loadedViews.has(view)) run(() => refreshView(view));
  }
  renderFlow();
  if (previous !== view) {
    window.scrollTo(0, 0);
    if (focusHeading) {
      const heading = byId(view + "-view").querySelector("h1");
      heading.tabIndex = -1;
      heading.focus({preventScroll: true});
    }
  }
}
function navigate(view, nextMode = "discover") {
  if (view === tab && (view !== "jobs" || mode === nextMode)) return;
  history.pushState(view === "jobs" ? {mode: nextMode} : null, "", "#" + view);
  activate(view, nextMode, true);
}
function readRoute() {
  const hash = location.hash.slice(1);
  if (hash === "main") return;
  const aliases = {discover: "jobs", shortlist: "jobs", review: "prepare", ledger: "deliver"};
  const view = Object.hasOwn(views, hash) ? hash : Object.hasOwn(aliases, hash) ? aliases[hash] : "jobs";
  const nextMode = hash === "shortlist" || (hash === "jobs" && history.state?.mode === "shortlist") ? "shortlist" : "discover";
  activate(view, nextMode);
}

const authModal = byId("auth-modal");
const authForm = byId("auth-mail-form");
const authProvider = byId("auth-provider");
const authCodeInput = byId("auth-code");
const authSave = byId("auth-save");
let authTrigger, authVersion = 0, authFormRevision = 0, authSaving = false, authDemo = false;

const mailStates = {
  ready: "已连接", configured_unverified: "已配置，待验证",
  permission_error: "连接权限待修复", needs_setup: "尚未连接",
};

function renderMailIndicator(connection, state) {
  const key = state?.mail_state || (state?.mail_ready ? "ready"
    : state?.mail_configured ? "configured_unverified" : "needs_setup");
  connection.classList.toggle("mint", key === "ready");
  connection.classList.toggle("warm", key !== "ready");
  connection.replaceChildren(el("span", "", "发件邮箱 · " + (mailStates[key] || mailStates.needs_setup)),
    ...(key !== "ready" ? [button(key === "configured_unverified" ? "验证邮箱连接" : "连接发件邮箱",
      event => openAuth(event.currentTarget))] : []));
}

function renderBossGreetingStatus(target, state) {
  const disabled = state?.boss_auto_greeting_disabled === true;
  target.classList.toggle("mint", disabled);
  target.classList.toggle("warm", !disabled);
  target.textContent = disabled ? "✓ 已关闭 BOSS 默认自动打招呼语"
    : "请先在 BOSS 关闭自动打招呼语，以便使用这里写好的内容。";
}

function renderAuthSummary(state) {
  const ready = state?.ready_count ?? Number(Boolean(state?.mail_ready));
  const total = state?.total_count ?? 4;
  const attention = Boolean(state?.attention_count > 0);
  const progress = ready === total ? total + "/" + total + " 已连"
    : ready ? "已连 " + ready + "/" + total : "未连接（可选）";
  const pillText = ready ? ready + "/" + total : "未连";
  const authButton = byId("auth-toggle");
  byId("auth-progress").textContent = pillText;
  authButton.classList.toggle("mint", ready === total && !attention);
  authButton.classList.toggle("is-attention", attention);
  authButton.setAttribute("aria-label", "连接与授权，" + progress);
  byId("auth-alert").hidden = !attention;
  byId("auth-ready-count").textContent = "已就绪 " + ready + " / " + total;
  for (const banner of all(".auth-mail-banner")) {
    // Keep the current control available for focus restoration while the dialog is open.
    if (!authModal.open || !banner.contains(authTrigger)) renderMailIndicator(banner, state);
  }
  for (const banner of all(".boss-greeting-status")) renderBossGreetingStatus(banner, state);
  const line = document.querySelector(".profile-readiness");
  if (line) line.textContent = profileReadiness().textContent;
}

function renderCustomMail() {
  const custom = authProvider.value === "custom";
  byId("auth-custom").hidden = !custom;
  for (const input of all("#auth-custom input")) input.disabled = !custom;
}

function authFeedback(id, message, error = false) {
  const target = byId(id);
  target.classList.toggle("is-error", error);
  target.textContent = message;
}

function renderAuthStatus(state, prefill) {
  const {mail, platforms = {}} = state;
  const mailState = mail.state || (mail.ready ? "ready" : mail.configured ? "configured_unverified" : "needs_setup");
  const fields = {
    "auth-provider": mail.provider || mail.profile_prefill?.provider,
    "auth-address": mail.address || mail.profile_prefill?.address,
    "auth-from-name": mail.from_name || mail.profile_prefill?.from_name,
  };
  if (prefill) {
    authProvider.selectedIndex = 0;
    if (!Array.from(authProvider.options).some(item => item.value === fields["auth-provider"])) {
      delete fields["auth-provider"];
    }
    for (const [id, value] of Object.entries(fields)) byId(id).value = value || "";
    renderCustomMail();
  }
  const provider = Array.from(authProvider.options).find(item => item.value === mail.provider);
  const status = byId("auth-mail-status");
  status.textContent = mailStates[mailState] + (provider ? " · " + provider.textContent : "");
  status.className = "badge " + (mailState === "ready" ? "mint"
    : mailState === "permission_error" ? "warm" : "");
  const statusDetail = byId("auth-mail-status-detail");
  statusDetail.hidden = !mail.error;
  statusDetail.textContent = mail.error || "";
  const configured = ["ready", "configured_unverified"].includes(mailState);
  byId("auth-mail-actions").hidden = !configured;
  byId("auth-mail-address").textContent = mail.address || "";
  byId("auth-mail-verify").hidden = mailState !== "configured_unverified";
  if (prefill || !configured) setAuthEdit(!configured);
  byId("auth-gmail").hidden = !mail.gmail_cli?.available;
  authDemo = state.demo_mode;
  authSave.disabled = authDemo || authSaving;
  byId("auth-mail-verify").disabled = authDemo || authSaving;
  byId("auth-demo-note").hidden = !authDemo;
  byId("auth-browser-install").hidden = state.ego_browser?.installed !== false;

  const platformStates = {
    ready: ["🟢 已连接", "mint"], unknown: ["⚪ 尚未检测", ""],
    needs_login: ["🟡 待扫码登录", "warm"], cooldown_risk: ["🟠 风控冷却中", "warm"],
  };
  const pending = [];
  byId("auth-platforms").replaceChildren(...["boss", "xhs", "shixiseng"].map(key => {
    const label = platformLabels[key];
    const platformState = platforms[key] || {};
    const [caption, tone] = platformStates[platformState.status] || platformStates.unknown;
    const ready = platformState.status === "ready";
    if (!ready) pending.push(label);
    return el("li", "auth-platform-card", el("strong", "", label), badge(caption, tone),
      ...(!ready ? [promptCard({title: "连接" + label,
        prompt: platformPrompt(label, key === "boss")})] : []));
  }));
  const batch = byId("auth-assistant");
  batch.hidden = pending.length < 2;
  batch.replaceChildren(...(batch.hidden ? [] : [promptCard({title: "一起检查未连接的平台",
    prompt: platformPrompt(pending.join("、"), pending.includes(platformLabels.boss))})]));
  const stateSummary = {
    ...summary?.auth_summary, ...state.summary,
    total_count: state.summary?.total_count ?? state.total_count ?? 4,
    sensitive_profile_fields_count: state.summary?.sensitive_profile_fields_count
      ?? state.sensitive_profile_fields_count ?? summary?.auth_summary?.sensitive_profile_fields_count,
    mail_state: mailState, mail_ready: mailState === "ready",
    mail_configured: configured || mailState === "permission_error",
    ready_count: state.summary?.ready_count ?? (
      Number(mailState === "ready") + ["boss", "xhs", "shixiseng"].filter(key => platforms[key]?.status === "ready").length),
    attention_count: state.summary?.attention_count ?? state.attention_count ?? summary?.auth_summary?.attention_count,
    boss_auto_greeting_disabled: platforms.boss?.auto_greeting_disabled,
  };
  if (summary) summary.auth_summary = stateSummary;
  renderAuthSummary(stateSummary);
}

function platformPrompt(labels, includesBoss) {
  return "请检查 " + labels + " 的连接状态。需要登录时打开对应页面，等我扫码并回复好了后接管核验。若平台正在冷却，请等待冷却结束。"
    + (includesBoss ? "连接 BOSS 后请核查并关闭默认自动打招呼语。" : "") + "请更新工作台的连接状态。";
}

function setAuthEdit(open) {
  authForm.hidden = !open;
  byId("auth-mail-edit").setAttribute("aria-expanded", String(open));
  byId("auth-mail-edit").textContent = open ? "收起配置" : "修改配置";
  if (!open) {
    authCodeInput.value = "";
    byId("auth-guide").hidden = true;
  }
}

let authProbing = false;
function setAuthProbing(active) {
  authProbing = active;
  const control = byId("auth-recheck");
  control.disabled = active;
  control.textContent = active ? "正在检测…" : "↻ 重新检测";
  authFeedback("auth-probe-feedback", active ? "正在检测连接状态，可以继续查看。" : "");
}

async function probeAuth(existingState) {
  if (authProbing) return;
  setAuthProbing(true);
  ++authVersion;
  try {
    const result = existingState ? {probing: true, status: existingState} : await api("auth/probe", "POST", {});
    if (result.status) renderAuthStatus(result.status, false);
    const deadline = Date.now() + 30000;
    let probing = result.probing ?? result.status?.probing;
    while (probing && Date.now() + 2000 < deadline) {
      await new Promise(resolve => setTimeout(resolve, 2000));
      const state = await api("auth/status", "GET", undefined, {timeout: Math.max(1, deadline - Date.now())});
      renderAuthStatus(state, false);
      probing = state.probing;
    }
    setAuthProbing(false);
    authFeedback("auth-probe-feedback", probing ? "检测仍在后台运行，稍后可重新查看。" : "连接状态已更新。");
  } catch (error) {
    setAuthProbing(false);
    authFeedback("auth-probe-feedback", error.message, true);
  }
}

async function refreshAuth(prefill = false) {
  const version = ++authVersion;
  const revision = authFormRevision;
  try {
    const state = await api("auth/status");
    if (version !== authVersion) return;
    renderAuthStatus(state, !authModal.hidden && prefill && revision === authFormRevision);
    byId("auth-load-error").hidden = true;
    if (state.probing) probeAuth(state);
  } catch (error) {
    if (version !== authVersion || authModal.hidden) return;
    authFeedback("auth-load-error", error.message, true);
    byId("auth-load-error").hidden = false;
  }
}

function openAuth(trigger) {
  if (tour) endTour();
  authTrigger = trigger;
  authDemo = Boolean(summary?.demo_mode);
  authSave.disabled = authDemo || authSaving;
  byId("auth-demo-note").hidden = !authDemo;
  byId("auth-browser-install").hidden = state.ego_browser?.installed !== false;
  authModal.hidden = false;
  authModal.showModal();
  refreshAuth(!authSaving);
}

byId("auth-toggle").addEventListener("click", event => openAuth(event.currentTarget));
byId("auth-close").addEventListener("click", () => authModal.close());
authModal.addEventListener("click", event => {
  if (event.target === authModal) authModal.close();
});
authModal.addEventListener("close", () => {
  if (authModal.open) return;
  authModal.hidden = true;
  authCodeInput.value = "";
  if (tour) return;
  const trigger = authTrigger?.isConnected && !authTrigger.closest("[hidden]") ? authTrigger : byId("auth-toggle");
  const indicator = trigger.closest(".auth-mail-banner");
  if (indicator) renderMailIndicator(indicator, summary?.auth_summary);
  const focus = indicator ? indicator.querySelector("button") || byId("auth-toggle") : trigger;
  focus.focus({preventScroll: true});
});
authModal.addEventListener("keydown", event => event.stopPropagation());
authProvider.addEventListener("change", () => {
  renderCustomMail();
  byId("auth-guide").hidden = true;
});
authForm.addEventListener("input", event => {
  if (event.target !== authCodeInput) ++authFormRevision;
});

byId("auth-open-guide").addEventListener("click", async event => {
  const control = event.currentTarget;
  const guide = byId("auth-guide");
  control.disabled = true;
  guide.hidden = false;
  guide.textContent = "正在打开网页邮箱…";
  const provider = authProvider.value;
  try {
    const result = await api("auth/mail/open-guide", "POST", {provider, address: byId("auth-address").value});
    const steps = Array.isArray(result.steps) ? result.steps : [];
    const link = externalLink(result.url, "打开网页邮箱 ↗");
    guide.replaceChildren(
      ...(link ? [el("p", "", link)] : []),
      ...(result.error ? [el("p", "auth-feedback is-error", result.error)] : []),
      ...(steps.length ? [el("ol", "", ...steps.map(step => el("li", "", step)))] : []));
    guide.hidden = authProvider.value !== provider || !guide.childNodes.length;
  } catch (error) {
    guide.replaceChildren(el("p", "auth-feedback is-error", error.message));
  } finally {
    control.disabled = false;
  }
});

authForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (authSaving || authDemo) return;
  const payload = {
    provider: authProvider.value, address: byId("auth-address").value,
    from_name: byId("auth-from-name").value, auth_code: authCodeInput.value,
  };
  if (payload.provider === "custom") {
    payload.smtp_host = byId("auth-smtp-host").value;
    payload.smtp_port = byId("auth-smtp-port").valueAsNumber;
    payload.imap_host = byId("auth-imap-host").value;
    payload.imap_port = byId("auth-imap-port").valueAsNumber;
  }
  authSaving = authSave.disabled = true;
  authFeedback("auth-mail-feedback", "正在测试发信与草稿箱连接…");
  try {
    const result = await api("auth/mail", "POST", payload);
    if (result.ok) {
      authCodeInput.value = "";
      authFeedback("auth-mail-feedback", "✅ 发信与草稿箱均已连通，已安全保存");
      await refreshAuth(true);
    } else {
      authFeedback("auth-mail-feedback", result.error || "邮箱连接未通过，请检查邮箱设置和授权码。", true);
      if (result.saved) await refreshAuth();
    }
  } catch (error) {
    authFeedback("auth-mail-feedback", error.message, true);
  } finally {
    authSaving = false;
    authSave.disabled = authDemo;
  }
});

byId("auth-recheck").addEventListener("click", () => probeAuth());
byId("auth-mail-edit").addEventListener("click", () => setAuthEdit(authForm.hidden));
byId("auth-mail-verify").addEventListener("click", async event => {
  if (authSaving || authDemo) return;
  const control = event.currentTarget;
  authSaving = control.disabled = authSave.disabled = true;
  authFeedback("auth-mail-feedback", "正在验证发信与邮箱文件夹权限…");
  try {
    const result = await api("auth/mail/verify", "POST", {});
    ++authVersion;
    if (result.status) renderAuthStatus(result.status, true);
    authFeedback("auth-mail-feedback", result.ok ? "✓ 邮箱连接已验证"
      : result.error || "邮箱连接未通过，请检查授权设置。", !result.ok);
  } catch (error) {
    authFeedback("auth-mail-feedback", error.message, true);
  } finally {
    authSaving = false;
    authSave.disabled = control.disabled = authDemo;
  }
});

let dismissedIntentError = "";
function renderIntentWarning() {
  const error = summary?.m0_error || "";
  if (!error) dismissedIntentError = "";
  byId("intent-warning-text").textContent = error;
  byId("intent-warning").hidden = !error || error === dismissedIntentError;
}
byId("intent-warning-close").addEventListener("click", () => {
  dismissedIntentError = summary?.m0_error || "";
  renderIntentWarning();
});

function refreshSummaryOnly(afterWrite = false) {
  if (summaryInFlight) {
    if (afterWrite) summaryQueued = true;
    return summaryInFlight;
  }
  summaryInFlight = (async () => {
    do {
      summaryQueued = false;
      try {
        const data = await api("summary");
        if (summaryQueued) continue;
        summary = data;
        byId("demo").hidden = !summary.demo_mode;
        renderAuthSummary(summary.auth_summary);
        renderIntentWarning();
        renderFlow();
        renderJobControls();
        if (tab === "jobs" && loadedViews.has("jobs")) renderFilters();
        if (tab === "deliver" && loadedViews.has("deliver") && !unsavedNotes.size
            && !document.activeElement?.closest(".ledger-entry")
            && !document.querySelector(".ledger-entry [aria-expanded=true]")) renderLedger();
      } catch (error) {
        if (!summaryQueued) throw error;
      }
    } while (summaryQueued);
  })().finally(() => { summaryInFlight = undefined; });
  return summaryInFlight;
}

function syncAfterSave(message) {
  if (message) notice(message);
  refreshSummaryOnly(true).catch(() => notice("已保存，顶部计数稍后自动同步"));
}

function loadRows(key, endpoint) {
  if (!dataRequests[key]) {
    const version = revisions[key];
    dataRequests[key] = api(endpoint).then(rows => {
      if (version !== revisions[key]) return;
      if (key === "jobs") {
        state.filterFunnel = rows.filter_funnel;
        rows = rows.opportunities;
      }
      state[key] = key === "materials" ? rows.filter(row => row.opportunity.status !== "applied") : rows;
    }).finally(() => { delete dataRequests[key]; });
  }
  return dataRequests[key];
}

function refreshView(view) {
  if (!viewRequests[view]) {
    viewRequests[view] = loadView(view).finally(() => { delete viewRequests[view]; });
  }
  return viewRequests[view];
}

async function loadView(view) {
  if (view === "profile" || view === "intent") {
    if (!tour || !overviewData[view]) await loadOverview(view);
    return;
  }
  const includeAll = byId("show-filtered").checked ? "&include_all=1" : "";
  const endpoints = {jobs: "opportunities?filter_funnel=1" + includeAll, materials: "materials", applications: "applications"};
  const keys = {jobs: ["jobs"], prepare: ["materials"], deliver: ["materials", "applications"]}[view];
  const requests = keys.map(key => loadRows(key, endpoints[key]));
  if (view === "deliver") requests.push(api("opportunities?status=queued").then(rows => {
    state.manualJobs = rows.filter(job => !job.delivery_route);
  }));
  await Promise.all(requests);
  if (view === "deliver" && summaryInFlight) await summaryInFlight.catch(() => {});
  loadedViews.add(view);
  if (tab !== view) return;
  if (view === "jobs") {
    renderFilters();
    renderJobControls();
    renderJobs({reload: !unsavedNotes.size && !document.activeElement?.closest(".notes")});
  } else if (view === "prepare") {
    if (!reviewSaving) renderReview();
  } else renderLedger();
  scheduleTourMeasure();
}

function refresh() {
  if (refreshInFlight) {
    refreshQueued = true;
    return refreshInFlight;
  }
  refreshInFlight = (async () => {
    do {
      refreshQueued = false;
      const results = await Promise.allSettled([refreshSummaryOnly(), refreshView(tab)]);
      if (summary) maybeAutoStartTour();
      const failure = results.find(result => result.status === "rejected");
      if (failure && !refreshQueued) throw failure.reason;
    } while (refreshQueued);
  })().finally(() => { refreshInFlight = undefined; });
  return refreshInFlight;
}

for (const [id, label] of [["", "全部"], ...Object.entries(platformLabels)]) {
  const filter = button(label, () => {
    platform = id;
    for (const control of byId("platform-filters").children) control.setAttribute("aria-pressed", String(control === filter));
    if (loadedViews.has("jobs")) renderJobs();
  }, "filter-pill");
  filter.setAttribute("aria-pressed", String(!id));
  byId("platform-filters").append(filter);
}
for (const field of ["query", "channel", "city", "track", "sort", "archived"]) {
  byId(field).addEventListener(field === "query" ? "input" : "change", () => {
    if (loadedViews.has("jobs")) renderJobs();
  });
}
byId("show-filtered").addEventListener("change", event => run(async () => {
  if (viewRequests.jobs) await viewRequests.jobs;
  await refreshView("jobs");
}, event.currentTarget));
byId("mode-discover").addEventListener("click", () => navigate("jobs"));
byId("mode-shortlist").addEventListener("click", () => navigate("jobs", "shortlist"));
byId("back-to-list").addEventListener("click", () => {
  split.classList.remove("show-detail");
  all(".job-title").find(title => title.dataset.jobTitle === selectedJob)?.focus();
});

byId("schedule-prompts").append(promptDrawer({items: [
  {
    title: "立即刷新岗位",
    prompt: "按我最新的求职意向更新一遍岗位，清理已关闭的机会，保留我已投的记录，把合适的新岗位放到工作台。",
  },
  {
    title: "配置定时自动增量更新",
    prompt: "请帮我设置定时任务，定期增量检查已连接的招聘平台与公司官网，保留我已投的记录。先和我确认执行时间与频率，再创建任务。",
  },
]}));
byId("schedule-toggle").addEventListener("click", () => {
  const open = byId("schedule-panel").hidden;
  setSchedule(open, !open);
});
byId("schedule-close").addEventListener("click", () => setSchedule(false, true));
document.addEventListener("click", event => {
  if (!byId("schedule-panel").hidden && !event.target.closest(".schedule-anchor")) {
    setSchedule(false, byId("schedule-panel").contains(document.activeElement));
  }
  if (!byId("prepare-confirmation").hidden && !event.target.closest("#prepare-confirmation, #prepare-copy")) {
    showPrepare(false);
  }
}, {capture: true});

byId("prepare-copy").addEventListener("click", () => {
  const confirmation = byId("prepare-confirmation");
  if (!confirmation.hidden) {
    showPrepare(false, true);
    return;
  }
  confirmation.replaceChildren(dismissibleGuide("✨ 准备材料", "收起准备材料提示",
    () => showPrepare(false, true), prepareGuide, prepareExamples));
  showPrepare(true);
  confirmation.closest(".job-scroll").scrollTop = 0;
});
function setupPills(id, entries, select) {
  const group = byId(id);
  for (const [key, label] of entries) {
    const control = button(label, () => {
      if (select(key) === false) return;
      for (const item of group.children) item.setAttribute("aria-pressed", String(item === control));
    }, "filter-pill");
    control.setAttribute("aria-pressed", String(!key));
    group.append(control);
  }
}

setupPills("review-filters", [["", "全部"], ["draft", "待审阅"], ["approved", "已通过"]], key => {
  if (reviewSaving) return false;
  reviewFilter = key;
  renderReview();
});
setupPills("deliver-channels", [["", "全部"], ["email", "邮箱"], ["boss", "BOSS"], ["portal", "官网"]], key => {
  ledgerChannel = key;
  renderLedgerList();
});
byId("deliver-stage").addEventListener("change", renderLedgerList);
byId("deliver-company").addEventListener("input", renderLedgerList);

byId("review-assist-panel").append(
  el("p", "muted", "助手可以逐项核对公司、岗位、到岗安排、附件和单页简历。最终通过仍由你决定。"),
  promptDrawer({items: [{title: "复核待审阅材料",
  prompt: "请复核「材料与审阅」里的待审阅材料，检查公司及岗位名称、日期、到岗安排、收件邮箱、岗位要求的附件、隐私与 PDF 单页完整性，以及 BOSS 开场白前 20 字。发现可核实的小错请修正并列出改动，保留原有经历叙述，遇到无法核实的内容请标出。"}]}));
byId("review-assist").addEventListener("click", () =>
  setInlinePrompt("review-assist-panel", "review-assist", byId("review-assist-panel").hidden));
byId("review-bulk").addEventListener("click", () => {
  if (!byId("review-bulk-confirm").hidden) {
    setInlinePrompt("review-bulk-confirm", "review-bulk", false, true);
    return;
  }
  byId("review-bulk-description").textContent =
    `通过全部 ${pendingReviews().length} 份待审阅材料？保存前的修改和缺项材料会跳过。`;
  setInlinePrompt("review-bulk-confirm", "review-bulk", true);
  byId("review-bulk-submit").focus();
});
byId("review-bulk-cancel").addEventListener("click", () =>
  setInlinePrompt("review-bulk-confirm", "review-bulk", false, true));
byId("review-bulk-submit").addEventListener("click", async event => {
  if (reviewSaving) return;
  const pending = pendingReviews();
  const skipped = pending.filter(row => unsavedMaterials.has(row.opportunity_id)).map(row => ({
    opportunity_id: row.opportunity_id, company_name: row.opportunity.company_name, job_title: row.opportunity.job_title,
    errors: ["有尚未保存的修改，请先保存后再审阅"],
  }));
  const ids = pending.filter(row => !unsavedMaterials.has(row.opportunity_id)).map(row => row.opportunity_id);
  reviewSaving = true;
  byId("review-pane").inert = true;
  byId("review-bulk-cancel").disabled = true;
  renderReviewToolbar();
  try {
    await run(async () => {
      const result = ids.length ? await api("materials/bulk-approve", "POST", {opportunity_ids: ids})
        : {approved: [], skipped: []};
      for (const id of result.approved) {
        mergeRow("materials", {opportunity_id: id, review_status: "approved"});
      }
      setInlinePrompt("review-bulk-confirm", "review-bulk", false, true);
      bulkReviewResult(result.approved, [...result.skipped, ...skipped]);
      if (tab === "prepare") renderReview();
      else if (tab === "deliver") renderLedger();
      if (ids.length) syncAfterSave();
    }, event.currentTarget);
  } finally {
    reviewSaving = false;
    byId("review-pane").inert = false;
    byId("review-bulk-cancel").disabled = false;
    renderReviewToolbar();
    if (byId("review-bulk-confirm").hidden && !byId("review-toolbar").hidden) {
      const control = byId("review-bulk").disabled ? byId("dispatch-toggle") : byId("review-bulk");
      control.focus({preventScroll: true});
    }
  }
});

byId("dispatch-toggle").addEventListener("click", () => navigate("deliver"));

byId("bulk-queue").addEventListener("click", async event => {
  const control = event.currentTarget;
  const ids = visibleJobs.filter(job => job.admitted !== 0).map(job => job.opportunity_id);
  if (!ids.length || mode !== "discover" || byId("archived").checked) return;
  await run(async () => {
    const result = await api("opportunities/bulk-status", "POST",
      {opportunity_ids: ids, status: "queued", used_select_all: true});
    if (!result.skipped) {
      for (const id of ids) updateJob({opportunity_id: id, status: "queued"});
      if (tab === "jobs") renderJobs({changedIds: ids});
    } else {
      // The bulk response contains totals, so reconcile the list when some rows were skipped.
      refreshView("jobs").catch(error => notice(error.message, true));
    }
    syncAfterSave("已将 " + result.updated + " 个岗位标为想投");
  }, control);
  control.disabled = byId("archived").checked || !visibleJobs.some(job => job.admitted !== 0);
});
byId("dismiss-hint").addEventListener("click", event => run(async () => {
  await api("meta/dismiss-auto-hint", "POST", {});
  if (summary?.[adoptionHintKey]) summary[adoptionHintKey].show = false;
  byId("auto-hint").hidden = true;
}, event.currentTarget));

const flowHeader = document.querySelector(".flow-header");
function setFlowCollapsed(collapsed) {
  flowHeader.classList.toggle("is-compact", collapsed);
  const toggle = byId("flow-toggle");
  toggle.textContent = collapsed ? "🗺️ 展开流程图" : "🗺️ 收起流程图";
  toggle.setAttribute("aria-expanded", String(!collapsed));
  byId("flow-diagram").inert = collapsed;
  byId("flow-compact").inert = !collapsed && !matchMedia("(max-width: 959px)").matches;
}
const compactScreen = matchMedia("(max-width: 959px)");
compactScreen.addEventListener("change", () => setFlowCollapsed(flowHeader.classList.contains("is-compact")));
setFlowCollapsed(false);
try { setFlowCollapsed(localStorage.getItem("jobflow-flow-collapsed") === "true"); } catch {}
byId("flow-toggle").addEventListener("click", () => {
  const collapsed = !flowHeader.classList.contains("is-compact");
  setFlowCollapsed(collapsed);
  try { localStorage.setItem("jobflow-flow-collapsed", String(collapsed)); } catch {}
});

const tourSteps = [
  {view: "jobs", selectors: ["#flow-diagram", "#flow-compact"], compact: ["#flow-compact", "#flow-diagram"],
    pos: "below-header-center", title: "工作台看与审，AI 助手负责执行",
    body: "工作台用来看岗位、审材料和查记录。执行操作需要能读写本机项目文件和运行命令的助手。在 WorkBuddy、Antigravity、Claude Code、Codex 或 Cursor 里用自然语言就能请助手整理资料、找岗、准备材料和协助投递。"},
  {view: "jobs", selectors: ["#auth-toggle"], pos: "below-topbar-right",
    title: "连接与授权，先体验也可以",
    body: "需要用邮箱或招聘平台时再连接。邮箱授权和平台登录态都留在本机，平时可以复用。公司官网在处理具体投递时按需打开。"},
  {view: "profile", selectors: ["#profile-content", "#profile-title"], pos: "bottom-left",
    title: "个人资料是你的求职上下文中心",
    body: "一份旧简历、指定本机目录建索引，或直接口述经历，都能开始。助手在工作台保存摘要和索引，原文件留在原处，准备简历和填网申时会引用这些资料。"},
  {view: "profile", selectors: ["#profile-companion"], pos: "bottom-left",
    title: "懂得工作原理，就可以直接聊",
    body: "右侧协作栏解释助手如何使用你的资料。遇到不知道怎么开口的情况，可以展开参考说法，也可以直接告诉助手手头有什么、想完成什么。"},
  {view: "intent", selectors: ["#intent-content", "#intent-title"], pos: "bottom-right",
    title: "求职意向可以从探索开始",
    body: "方向模糊时，先和助手聊兴趣、经历与现实约束，看看有哪些岗位值得尝试。目标更清楚后，可以只微调城市、方向或到岗等条件。"},
  {view: "jobs", selectors: ["#schedule-toggle", ".jobs-bar"], pos: "bottom-right",
    title: "发现岗位，汇总多平台并定时更新",
    body: "助手按你的求职意向汇总招聘平台和公司官网的岗位，可以单次刷新，也可以定时增量更新。已投岗位始终留在投递记录。"},
  {view: "jobs", selectors: [".mode-switch", ".job-stream"], pos: "bottom-right",
    title: "先挑一两个想投岗位试试",
    body: "阅读岗位介绍，把感兴趣的标为「想投」，再切到「查看想投」请助手准备材料。先用一两个岗位熟悉流程，之后可以批量操作。"},
  {view: "prepare", selectors: ["#review-toolbar", "#workbench", "#prepare-empty .empty-state"], pos: "bottom-right",
    title: "材料与审阅，一屏核对简历和文案",
    body: "对照岗位要求检查简历和投递文案，可以直接微调，也可以请助手复核。材料必须经你通过审阅，才能进入投递核对。"},
  {view: "deliver", selectors: ["#deliver-ready", "#ledger-list .ledger-entry", "#ledger-list .empty-state"], pos: "bottom-right",
    title: "投递与记录，两道确认后逐笔留证",
    body: "先通过材料审阅，再核对本批公司、目标地址和附件并明确确认。官网表单填好后由你亲手提交。回执或截图可在投递记录里回查。"},
];
const tourSlots = ["bottom-right", "bottom-left", "bottom-center", "below-header-center", "below-header-left"];
const tourOverlay = byId("tour-overlay");
const tourCard = byId("tour-card");
const tourMobile = matchMedia("(max-width: 767px)");
const tourKey = () => summary?.demo_mode ? "jobflow-tour-v3-demo-done" : "jobflow-tour-v3-real-done";
const background = [flowHeader, byId("main"), byId("intent-warning"), document.querySelector(".skip")];
let tour;
let tourFrame = 0;
let tourAutoChecked = false;

function roundedHolePath(x, y, width, height, radius) {
  const r = Math.min(radius, width / 2, height / 2);
  const right = x + width, bottom = y + height;
  return ["M " + (x + r), y, "H", right - r, "A", r, r, 0, 0, 1, right, y + r,
    "V", bottom - r, "A", r, r, 0, 0, 1, right - r, bottom,
    "H", x + r, "A", r, r, 0, 0, 1, x, bottom - r,
    "V", y + r, "A", r, r, 0, 0, 1, x + r, y, "Z"].join(" ");
}

function placeTourCard(rect, preferred, vw, vh) {
  if (!rect) {
    tourCard.dataset.pos = "center";
    return null;
  }
  const slots = tourMobile.matches ? ["dock-bottom", "dock-top"] : [preferred, ...tourSlots, "dock-bottom", "dock-top"];
  for (const slot of new Set(slots)) {
    tourCard.dataset.pos = slot;
    const box = tourCard.getBoundingClientRect();
    if (box.top < 8 || box.bottom > vh - 8 || box.left < 8 || box.right > vw - 8) continue;
    if (box.right + 8 <= rect.left || box.left - 8 >= rect.right ||
        box.bottom + 8 <= rect.top || box.top - 8 >= rect.bottom) return rect;
  }
  // Large panels can fill the viewport. Keep their visible portion above or below the card.
  tourCard.dataset.pos = "dock-bottom";
  const bottom = tourCard.getBoundingClientRect().top - 8;
  tourCard.dataset.pos = "dock-top";
  const top = tourCard.getBoundingClientRect().bottom + 8;
  const above = Math.min(rect.bottom, bottom) - rect.top;
  const below = rect.bottom - Math.max(rect.top, top);
  if (above >= below) {
    tourCard.dataset.pos = "dock-bottom";
    return above > 4 ? {...rect, bottom: Math.min(rect.bottom, bottom)} : null;
  }
  return below > 4 ? {...rect, top: Math.max(rect.top, top)} : null;
}

function scheduleTourMeasure() {
  if (!tour || tourFrame) return;
  tourFrame = requestAnimationFrame(() => {
    tourFrame = 0;
    if (!tour || tour.awaitingOverview) return;
    const step = tourSteps[tour.index];
    const vw = document.documentElement.clientWidth;
    const vh = document.documentElement.clientHeight;
    const compactFlow = compactScreen.matches || flowHeader.classList.contains("is-compact");
    const selectors = (compactFlow && step.compact) || step.selectors;
    const target = selectors.map(selector => document.querySelector(selector)).find(node => {
      if (!node || node.closest("[hidden]") || node.getAttribute("aria-busy") === "true") return false;
      const {width, height} = node.getBoundingClientRect();
      return width > 4 && height > 4 && getComputedStyle(node).visibility === "visible";
    });
    let rect = null;
    let path = "M 0 0 H " + vw + " V " + vh + " H 0 Z";
    if (target) {
      let box = target.getBoundingClientRect();
      const minTop = flowHeader.contains(target) ? 4 : flowHeader.getBoundingClientRect().bottom;
      if (tour.scrollTarget && (box.top < minTop || box.top > vh / 2 || box.bottom > vh)) {
        target.scrollIntoView({block: "start", behavior: "instant"});
        box = target.getBoundingClientRect();
      }
      tour.scrollTarget = false;
      const clamp = (value, limit) => Math.max(4, Math.min(value, limit - 4));
      const left = clamp(box.left - 5, vw), top = clamp(Math.max(box.top - 5, minTop), vh);
      const right = clamp(box.right + 5, vw), bottom = clamp(box.bottom + 5, vh);
      if (right > left && bottom > top) rect = {left, top, right, bottom};
    }
    rect = placeTourCard(rect, step.pos, vw, vh);
    if (rect) path += " " + roundedHolePath(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, 12);
    tourOverlay.setAttribute("viewBox", "0 0 " + vw + " " + vh);
    byId("tour-scrim").setAttribute("d", path);
    for (const ring of [byId("tour-ring"), byId("tour-ring-glow")]) {
      ring.setAttribute("x", rect?.left ?? 0);
      ring.setAttribute("y", rect?.top ?? 0);
      ring.setAttribute("width", rect ? rect.right - rect.left : 0);
      ring.setAttribute("height", rect ? rect.bottom - rect.top : 0);
    }
  });
}

const tourDots = tourSteps.map((step, index) => {
  const control = button("", () => showTourStep(index), "tour-dot");
  control.setAttribute("aria-label", `步骤 ${index + 1}，${step.title}`);
  return control;
});
byId("tour-dots").append(...tourDots);

async function showTourStep(index) {
  const active = tour;
  active.index = index;
  const step = tourSteps[index];
  const overview = step.view === "profile" || step.view === "intent";
  active.awaitingOverview = overview && !overviewData[step.view];
  active.scrollTarget = true;
  activate(step.view, "discover", false);
  byId("tour-step").textContent = `步骤 ${index + 1} / ${tourSteps.length}`;
  byId("tour-title").textContent = step.title;
  byId("tour-body").textContent = step.body;
  byId("tour-prev").disabled = index === 0;
  byId("tour-next").textContent = index === tourSteps.length - 1 ? "开始使用 ✓" : "下一步";
  tourDots.forEach((control, i) => {
    if (i === index) control.setAttribute("aria-current", "step");
    else control.removeAttribute("aria-current");
  });
  if (index === 0 && document.activeElement === byId("tour-prev")) byId("tour-next").focus();
  if (active.awaitingOverview) {
    let timer;
    try {
      await Promise.race([loadOverview(step.view), new Promise(resolve => { timer = setTimeout(resolve, 350); })]);
    } finally {
      clearTimeout(timer);
    }
    if (tour !== active || tour.index !== index) return;
    active.awaitingOverview = false;
  }
  scheduleTourMeasure();
}

function startTour(trigger) {
  if (tour) return;
  tourAutoChecked = true;
  tour = {tab, mode, trigger, scrollX, scrollY, index: 0, storageKey: tourKey()};
  if (authModal.open) authModal.close();
  if (proofLightbox.open) proofLightbox.close();
  setSchedule(false);
  showPrepare(false);
  closeReviewPanels();
  for (const node of background) node.inert = true;
  tour.observer = new ResizeObserver(() => {
    if (tour) tour.scrollTarget = true;
    scheduleTourMeasure();
  });
  tour.observer.observe(flowHeader);
  tour.observer.observe(byId("main"));
  window.addEventListener("resize", scheduleTourMeasure);
  window.addEventListener("scroll", scheduleTourMeasure, true);
  tourCard.dataset.pos = "center";
  tourCard.hidden = false;
  tourOverlay.removeAttribute("hidden");
  showTourStep(0);
  for (const view of ["profile", "intent"]) {
    if (!overviewData[view]) loadOverview(view);
  }
  byId("tour-next").focus({preventScroll: true});
}

function endTour(completed = false) {
  if (!tour) return;
  const saved = tour;
  tour = null;
  try { localStorage.setItem(saved.storageKey, "1"); } catch {}
  cancelAnimationFrame(tourFrame);
  tourFrame = 0;
  saved.observer.disconnect();
  window.removeEventListener("resize", scheduleTourMeasure);
  window.removeEventListener("scroll", scheduleTourMeasure, true);
  tourCard.hidden = true;
  tourOverlay.setAttribute("hidden", "");
  delete tourCard.dataset.pos;
  for (const node of background) node.inert = false;
  activate(saved.tab, saved.mode, false);
  if (saved.tab !== "jobs") mode = saved.mode;
  window.scrollTo(saved.scrollX, saved.scrollY);
  const trigger = saved.trigger?.isConnected ? saved.trigger : byId(saved.trigger?.id);
  const target = trigger && !trigger.closest("[hidden]") ? trigger : byId(saved.trigger ? "tour-toggle" : "main");
  target.focus({preventScroll: true});
  if (completed) notice("引导已完成，随时可点顶栏「新手引导」重看");
}

function advanceTour() {
  if (tour.index === tourSteps.length - 1) endTour(true);
  else showTourStep(tour.index + 1);
}

function handleTourKey(event) {
  if (event.key === "Tab") {
    const controls = Array.from(tourCard.querySelectorAll("button:not(:disabled)"));
    const index = controls.indexOf(document.activeElement);
    const next = index < 0 ? (event.shiftKey ? controls.length - 1 : 0)
      : (index + (event.shiftKey ? -1 : 1) + controls.length) % controls.length;
    event.preventDefault();
    controls[next].focus();
  } else if (["Escape", "ArrowRight", "ArrowLeft"].includes(event.key)) {
    event.preventDefault();
    if (event.key === "Escape") endTour();
    else if (event.key === "ArrowRight") advanceTour();
    else if (tour.index) showTourStep(tour.index - 1);
  }
}

function maybeAutoStartTour() {
  if (tourAutoChecked) return;
  tourAutoChecked = true;
  const override = new URLSearchParams(location.search).get("tour");
  let seen = false;
  try { seen = localStorage.getItem(tourKey()) === "1"; } catch {}
  const counts = summary.counts || {};
  const empty = ["candidate", "queued", "ignored", "expired", "applied", "materials_draft", "materials_approved"]
    .every(key => !Number(counts[key])) && !Number(summary.application_count);
  if (!location.hash && empty && !summary.pipeline_steps?.find(step => step.id === "profile")?.ready) {
    history.replaceState(null, "", "#profile");
    activate("profile");
  }
  const optedIn = override === "1" || (!seen && (summary.demo_mode || empty));
  if (override !== "0" && optedIn) requestAnimationFrame(() => {
    if (!tour) startTour();
  });
}

byId("tour-toggle").addEventListener("click", event => startTour(event.currentTarget));
byId("tour-close").addEventListener("click", () => endTour());
byId("tour-skip").addEventListener("click", () => endTour());
byId("tour-prev").addEventListener("click", () => showTourStep(tour.index - 1));
byId("tour-next").addEventListener("click", advanceTour);

document.addEventListener("keydown", event => {
  if (event.isComposing) return;
  if (tour) {
    handleTourKey(event);
    return;
  }
  if (proofLightbox.open) return;
  if (event.key === "Escape") {
    const panel = [
      ["schedule-panel", setSchedule], ["prepare-confirmation", showPrepare], ["review-bulk-confirm", (open, focus) => setInlinePrompt("review-bulk-confirm", "review-bulk", open, focus)],
      ["review-assist-panel", (open, focus) => setInlinePrompt("review-assist-panel", "review-assist", open, focus)],
    ].find(([id]) => !byId(id).hidden);
    if (panel) {
      event.preventDefault();
      panel[1](false, true);
      return;
    }
  }
  if (tab === "prepare" && (event.metaKey || event.ctrlKey) && event.key === "Enter" && !event.repeat) {
    const approve = byId("approve-material");
    if (approve && !approve.closest("[hidden]")) {
      event.preventDefault();
      approve.click();
    }
    return;
  }
  if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey ||
      event.target.closest?.("input,textarea,select,[contenteditable],.flow-header,.schedule-anchor,.inline-prompt")) return;
  if (tab === "prepare" && !event.repeat && ["j", "k"].includes(event.key.toLowerCase())) {
    event.preventDefault();
    const forward = event.key.toLowerCase() === "j";
    selectMaterial(nextMaterial(forward ? 1 : -1), true);
  }
  if (tab === "jobs" && byId("schedule-panel").hidden && ["ArrowUp", "ArrowDown"].includes(event.key)) {
    const index = visibleJobs.findIndex(job => job.opportunity_id === selectedJob);
    const next = visibleJobs[index + (event.key === "ArrowUp" ? -1 : 1)];
    if (!next) return;
    event.preventDefault();
    selectJob(next.opportunity_id, {scroll: true});
    if (event.target.closest?.(".job-card")) {
      all(".job-title").find(title => title.dataset.jobTitle === next.opportunity_id)?.focus({preventScroll: true});
    }
  }
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !authModal.hidden) {
    if (!authSaving) refreshAuth();
    return;
  }
  if (document.hidden || reviewSaving || unsavedMaterials.size || unsavedNotes.size) return;
  if (document.activeElement?.closest(".editor,.notes") || document.querySelector(".ledger-entry [aria-expanded=true]")) return;
  run(refresh);
});
window.addEventListener("hashchange", readRoute);
window.addEventListener("popstate", readRoute);
document.querySelector(".skip").addEventListener("click", event => {
  event.preventDefault();
  byId("main").focus();
});
renderCompanions();
readRoute();
if (!tab) activate("jobs", "discover");
