const aliases = {
  name: ["姓名", "真实姓名", "应聘者姓名", "中文姓名", "name", "full name", "fullname"],
  phone: ["手机", "手机号", "手机号码", "联系电话", "电话号码", "电话", "phone", "mobile", "phone number"],
  email: ["邮箱", "电子邮箱", "电子邮件", "邮件地址", "email", "e-mail", "email address"],
  school: ["学校", "学校名称", "毕业院校", "院校", "school", "university"],
  major: ["专业", "所学专业", "major", "field of study"],
  graduation: ["毕业时间", "毕业日期", "预计毕业时间", "graduation", "graduation date"],
  portfolio_url: ["作品集", "作品集链接", "个人网站", "portfolio", "portfolio url", "website"],
  project_role: ["项目角色", "项目职责", "project role"],
  project_name: ["项目名称", "项目名", "project name"],
};
const normalize = (value) => String(value ?? "").normalize("NFKC").toLowerCase()
  .replace(/[\s_\-:：*]+/g, "").trim();

async function uploadResume(page, resume, fields) {
  const files = fields.filter(({ type, writable }) => type === "file" && writable);
  const identified = files.filter((field) => /简历|resume|curriculum vitae|\bcv\b/i.test(
    [field.label, field.name, field.dom_id].join(" ")));
  const upload = identified.length === 1 ? identified[0] :
    !identified.length && files.length === 1 &&
      !/照片|证件|成绩|身份证|头像|cover letter|photo|transcript/i.test(files[0].label) &&
      (!files[0].accept || /pdf|application\/\*|\*\/\*/i.test(files[0].accept)) ? files[0] : null;
  if (upload) {
    if (upload.has_file) return false;
    const receipt = await withTimeout(page.setInputFiles(upload.selector_hint, [resume]), 15000, "Resume upload");
    if (receipt?.dialog) throw new BrowserPause("paused_risk", "Browser displayed a dialog during upload");
    return true;
  }

  if (fields.some((field) => field.type === "file" && field.has_file)) return false;
  const chooserSelector = await evaluatePage(page, () => {
    const buttons = [...document.querySelectorAll("button,[role=button]")].filter((node) =>
      node.getClientRects().length && !node.disabled && node.getAttribute("aria-disabled") !== "true" &&
      !node.closest("a[href]") && !(node.localName === "button" && node.form && node.type !== "button") &&
      /^(?:上传简历|选择简历|上传我的简历|upload (?:a |your )?(?:resume|cv)|choose (?:resume|cv))$/i
        .test((node.getAttribute("aria-label") || node.innerText).trim()));
    if (buttons.length !== 1) return "";
    const parts = [];
    for (let node = buttons[0]; node && node !== document.body; node = node.parentElement) {
      parts.unshift(node.localName + ":nth-child(" + ([...node.parentElement.children].indexOf(node) + 1) + ")");
    }
    return "body > " + parts.join(" > ");
  });
  if (!chooserSelector) throw new Error("No unambiguous resume upload control was found");
  const waiting = page.waitForFileChooser({ timeout: 7000 });
  waiting.catch(() => {});
  const click = await clickPage(page, chooserSelector, { label: "Open resume file chooser" });
  if (click?.dialog) throw new BrowserPause("paused_risk", "Browser displayed a dialog during upload");
  await checkPage(page);
  const chooser = await waiting;
  const uploaded = await withTimeout(chooser.setFiles(resume), 15000, "Resume upload");
  if (uploaded?.dialog) throw new BrowserPause("paused_risk", "Browser displayed a dialog during upload");
  return true;
}

function desiredValue(field, answers) {
  const keys = [field.id, field.selector_hint, field.dom_id, field.name, field.label, field.placeholder]
    .map(normalize).filter(Boolean);
  return keys.map((key) => answers.get(key)).find((value) => value !== undefined);
}

async function setField(page, field, value, overwrite = false, nonReferral = false) {
  return evaluatePage(page, ({ field, value, overwrite, nonReferral }) => {
    const node = document.querySelector(field.selector_hint);
    if (!node || node.disabled || node.readOnly) return false;
    const tag = node.localName;
    const type = tag === "select" ? tag : tag === "input" ? node.type : node.getAttribute("role") || tag;
    if (type !== field.type || (field.dom_id && node.id !== field.dom_id) ||
        (field.name && node.name !== field.name)) return false;
    const normalize = (input) => String(input ?? "").normalize("NFKC").toLowerCase().trim();
    const emit = () => {
      node.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
      node.dispatchEvent(new Event("change", { bubbles: true }));
      node.dispatchEvent(new FocusEvent("blur", { bubbles: true, composed: true }));
      node.dispatchEvent(new FocusEvent("focusout", { bubbles: true, composed: true }));
    };
    if (["checkbox", "radio"].includes(type)) {
      const group = node.closest("fieldset,[role=radiogroup]");
      if (node.checked || node.getAttribute("aria-checked") === "true" ||
          (type === "radio" && group?.querySelector('[role=radio][aria-checked=true],input[type=radio]:checked')) ||
          (type === "radio" && node.name && [...document.querySelectorAll('input[type="radio"]')]
        .some((other) => other.form === node.form && other.name === node.name && other.checked))) return false;
      const choices = (Array.isArray(value) ? value : [value]).map(normalize);
      if (!choices.includes(normalize(field.option_value)) && !choices.includes(normalize(field.option_label)) &&
          !(type === "checkbox" && value === true)) return false;
      if (type === "radio" && field.option_value === "on" && !choices.includes(normalize(field.option_label))) return false;
      // Native activation updates checked state and React's change tracking.
      node.click();
      node.dispatchEvent(new FocusEvent("blur", { bubbles: true }));
      return node.checked || node.getAttribute("aria-checked") === "true";
    }
    if (tag === "select") {
      const selected = [...node.selectedOptions].filter((option) => option.value && !option.disabled);
      if (selected.length && !overwrite) return false;
      const wanted = (Array.isArray(value) ? value : [value]).map(normalize);
      if (!node.multiple && wanted.length !== 1) return false;
      const matches = [...node.options].filter((option) => !option.disabled && option.value &&
        (!nonReferral || !/内推|推荐人|referr/i.test(option.text)) &&
        (wanted.includes(normalize(option.value)) || wanted.includes(normalize(option.text))));
      if (matches.length !== wanted.length) return false;
      if (node.multiple) {
        for (const option of node.options) option.selected = matches.includes(option);
      } else {
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(node, matches[0].value);
      }
      emit();
      return true;
    }
    if (tag !== "textarea" && (tag !== "input" ||
        !["text", "search", "tel", "email", "url", "number", "date", "month", "week", "time", "datetime-local"].includes(type))) return false;
    if ((node.value.trim() && (!overwrite || node.value.trim().replace(/\s+/g, " ") !== field.current)) ||
        Array.isArray(value) || typeof value === "boolean" || typeof value === "object") return false;
    const next = String(value);
    if (node.maxLength >= 0 && next.length > node.maxLength) return "max_length_exceeded";
    const prototype = tag === "textarea" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(prototype, "value").set.call(node, next);
    if (!node.value || node.validity.badInput) return false;
    emit();
    return true;
  }, { field, value, overwrite, nonReferral });
}

async function setCombobox(page, field, value, original, nonReferral = false) {
  const wanted = (Array.isArray(value) ? value : [value])
    .filter((entry) => ["string", "number"].includes(typeof entry)).map(normalize);
  if (!wanted.length) return false;
  const control = await evaluatePage(page, ({ selector, current }) => {
    const node = document.querySelector(selector);
    if (!node || node.disabled || node.getAttribute("aria-disabled") === "true" ||
        node.matches(".is-disabled,.ant-select-disabled,.arco-select-disabled")) return false;
    if (node.matches('button[type=submit],input[type=submit]')) return false;
    return !current || node.getClientRects().length > 0;
  }, { selector: field.selector_hint, current: field.current });
  if (!control) return false;
  await clickObserved(page, field.selector_hint, "Open application dropdown");
  const deadline = Date.now() + 1000;
  let option;
  do {
    await checkPortalTarget(page, original);
    option = await evaluatePage(page, ({ selector, wanted, nonReferral }) => {
      const node = document.querySelector(selector);
      if (!node) return null;
      const child = node.querySelector("[aria-controls],[aria-owns]");
      const linked = (node.getAttribute("aria-controls") || node.getAttribute("aria-owns") ||
        child?.getAttribute("aria-controls") || child?.getAttribute("aria-owns") || "").split(/\s+/)
        .map((id) => document.getElementById(id)).filter(Boolean);
      const options = '[role=option],.arco-select-option,.ant-select-item-option,.el-select-dropdown__item,.beisen-select-option,.bs-select-option';
      // Unlinked widgets commonly render the only visible menu in a body-level overlay.
      const visible = (el) => el.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
      const menus = linked.filter(visible);
      const close = (input) => String(input ?? "").normalize("NFKC").toLowerCase().replace(/[\s_\-:：*]+/g, "");
      const candidates = [...new Set((menus.length ? menus : [document]).flatMap((root) =>
        [...root.querySelectorAll(options)]))].filter((el) => visible(el) &&
        !el.matches('[aria-disabled=true],:disabled,.is-disabled,.arco-select-option-disabled,.ant-select-item-option-disabled') &&
        (!nonReferral || !/内推|推荐人|referr/i.test(el.innerText)));
      const matches = wanted.map((choice) => candidates.filter((el) =>
        [el.innerText, el.getAttribute("aria-label"), el.getAttribute("data-value")].some((text) => close(text) === choice)
      ).filter((el) => !candidates.some((other) => el !== other && el.contains(other) &&
        close(other.innerText) === choice))).find((matches) => matches.length === 1) || [];
      if (matches.length !== 1 || matches[0].closest('button[type=submit],input[type=submit],a[href]')) return null;
      const parts = [];
      for (let el = matches[0]; el !== document.body; el = el.parentElement) {
        parts.unshift(el.localName + ":nth-child(" + ([...el.parentElement.children].indexOf(el) + 1) + ")");
      }
      return { selector: "body > " + parts.join(" > "), text: matches[0].innerText };
    }, { selector: field.selector_hint, wanted, nonReferral });
    if (!option) await sleep(100);
  } while (!option && Date.now() < deadline);
  if (!option) return false;
  await clickObserved(page, option.selector, "Choose application dropdown option");
  await sleep(150);
  await checkPortalTarget(page, original);
  const readback = (await evaluatePage(page, readForm)).find((entry) =>
    entry.selector_hint === field.selector_hint && entry.type === field.type && entry.label === field.label);
  return Boolean(readback?.current && [...wanted, normalize(option.text)].includes(normalize(readback.current)));
}

async function waitForResumeParsing(page, original) {
  const deadline = Date.now() + 5000;
  // Observe provider parsing without activating generic confirmation or continue controls.
  do {
    await checkPortalTarget(page, original);
    await sleep(250);
  } while (Date.now() < deadline);
}

function readBackDiff(fields, profile) {
  const checks = [];
  for (const [field, names] of Object.entries(aliases)) {
    const expected = profile[field];
    if (typeof expected !== "string" || !expected.trim()) continue;
    const keys = [field, ...names].map(normalize);
    const matches = fields.filter((entry) => entry.visible && entry.type !== "file" &&
      [entry.label, entry.name, entry.placeholder].some((name) => keys.includes(normalize(name))));
    if (matches.length !== 1) continue;
    const current = matches[0];
    const reason = !current.current ? "parsed_empty" : normalize(current.current) !== normalize(expected) ?
      "mismatch_detected" : "";
    if (reason) checks.push({ field_id: current.id, reason });
  }
  return checks;
}

function collapsedSections() {
  const names = /^(作品集?|竞赛(?:经历)?|获奖(?:经历)?|证书|语言(?:能力)?|社交(?:账号|媒体)?|个人主页|GitHub|项目经历)$/i;
  const visible = (el) => el.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
  return [...new Set([...document.querySelectorAll('button,a,[role=button]')]
    .filter((node) => visible(node) && !node.disabled && node.getAttribute("aria-disabled") !== "true" &&
      /^(?:[+＋]\s*)?(?:添加|新增|add)(?:\s*(?:作品集?|竞赛|获奖|证书|语言|社交账号|个人主页|GitHub|项目经历))?$/i.test(node.innerText.trim()))
    .map((node) => {
      const direct = node.innerText.trim().replace(/^(?:[+＋]\s*)?(?:添加|新增|add)\s*/i, "");
      if (names.test(direct)) return direct;
      let section = node.parentElement;
      for (let depth = 0; section && depth < 4; depth++, section = section.parentElement) {
        const headings = [...section.querySelectorAll('h2,h3,h4,legend,[role=heading],.section-title,.module-title')].filter(visible);
        const matches = headings.map((heading) => heading.innerText.trim()).filter((name) => names.test(name));
        if (matches.length === 1) return matches[0];
      }
      return "manual_section";
    }))];
}

async function capturePortalProof(page, proofPath) {
  const filename = absolute(proofPath, "proof_path");
  await fs.mkdir(path.dirname(filename), { recursive: true, mode: 0o700 });
  const size = await evaluatePage(page, () => {
    const root = document.scrollingElement || document.documentElement;
    return { height: root.scrollHeight, width: root.scrollWidth };
  });
  if (size.height > 0 && size.height <= 8000 && typeof page.cdp === "function") {
    const { data } = await withTimeout(page.cdp("Page.captureScreenshot", {
      format: "jpeg", quality: 82, captureBeyondViewport: true,
      clip: { x: 0, y: 0, ...size, scale: 1 },
    }), 10000, "Portal proof screenshot");
    if (!data) throw new Error("Browser returned no screenshot");
    await fs.writeFile(filename, Buffer.from(data, "base64"), { mode: 0o600 });
  } else {
    await withTimeout(page.screenshot({ path: filename }), 10000, "Portal proof screenshot");
  }
  await fs.chmod(filename, 0o600);
}

function missingRequired(fields, uploadedResume) {
  return [...new Set(fields.filter((field) => {
    if (!field.required || (!field.visible && field.type !== "file") ||
        ["hidden", "submit", "button", "reset", "image"].includes(field.type)) return false;
    if (field.type === "file") {
      if (field.has_file) return false;
      return !uploadedResume || !(/简历|resume|curriculum vitae|\bcv\b/i.test(
        [field.name, field.dom_id, field.label].join(" ")) || fields.filter((item) => item.type === "file").length === 1);
    }
    if (field.type === "radio" && field.group_key) {
      return !fields.some((other) => other.group_key === field.group_key && other.checked);
    }
    if (field.type === "radio" || field.type === "checkbox") return !field.checked;
    return !field.current;
  }).map((field) => field.id))];
}

const restrictedConsent = /竞业|背调|背景调查|征信|授权第三方|non[- ]?compet|background check|credit check|third[- ]party authori[sz]ation/i;
const privacyConsent = /隐私政策|隐私声明|隐私协议|个人信息保护(?:声明|政策)|privacy (?:policy|notice)/i;
const sourceQuestion = /信息来源|渠道来源|招聘渠道|应聘渠道|来源渠道|投递渠道|职位来源|如何.{0,12}(?:得知|了解)|从何处|how did you (?:hear|find)|(?:application|recruitment) source/i;

function repairFor(field, overwrites) {
  const entry = desiredValue(field, overwrites);
  const value = typeof entry === "object" && entry !== null ? entry.to : entry;
  if (!["string", "number"].includes(typeof value)) return {};
  if (!field.current) return { value };
  const current = normalize(field.current);
  const expected = normalize(value);
  if (current === expected) return {};
  const exact = typeof entry === "object" && entry.from && current === normalize(entry.from);
  const fragments = new Set([...overwrites.values()].map((candidate) =>
    normalize(candidate && typeof candidate === "object" ? candidate.to : candidate))
    .filter((fragment) => fragment.length >= 2 && current.includes(fragment)));
  const labeledMerge = /(?:项目名称|项目角色|项目职责|project (?:name|role))\s*[:：].+(?:项目名称|项目角色|项目职责|project (?:name|role))\s*[:：]/i.test(field.current);
  return exact || current.includes(expected) && (fragments.size >= 2 || labeledMerge)
    ? { value, overwrite: true } : {};
}

const result = { status: "success", kept_pages: [], results: [], stop_reason: "", error: "" };

await finishRun("jobflow-portal-fill", result, async (config, task) => {
  if (config.mode && config.mode !== "fill_and_pause") throw new Error("Unknown portal fill mode");
  const checkpoint = () => writeCheckpoint(config._checkpoint_path, result);
  for (const item of config.items || []) {
    const row = {
      opportunity_id: item.opportunity_id, page_label: "", space_name: config.task_name, item_status: "failed",
      uploaded_resume: false, unchecked_attachment: true, read_back_diff: [], warnings: [],
      filled_fields: [], unfilled_required: [], collapsed_sections_available: [], detail: "",
    };
    result.results.push(row);
    let page;
    try {
      const resume = absolute(item.resume_pdf_path, "resume_pdf_path");
      if (path.extname(resume).toLowerCase() !== ".pdf" || !(await fs.stat(resume)).isFile()) {
        throw new Error("Resume must be an existing PDF file");
      }
      const portalUrl = webUrl(item.portal_url);
      if (portalUrl.protocol !== "https:" &&
          !["localhost", "127.0.0.1", "[::1]"].includes(portalUrl.hostname)) {
        throw new Error("Resume upload requires an HTTPS portal");
      }
      page = result.kept_pages.length ? await task.newPage() : await getWorkPage(task);
      row.page_label = page.label;
      await navigate(page, portalUrl.href);
      page = await waitForPortalForm(task, page, portalUrl);
      row.page_label = page.label;
      const beforeUpload = await evaluatePage(page, readForm);
      await checkPortalTarget(page, portalUrl);
      row.uploaded_resume = await uploadResume(page, resume, beforeUpload);
      result.kept_pages.push(page.label);
      if (row.uploaded_resume) {
        await waitForResumeParsing(page, portalUrl);
        const expectedDigest = sha256Hex(await fs.readFile(resume));
        const selectedDigest = await evaluatePage(page, async () => {
          const files = [...document.querySelectorAll('input[type=file]')].flatMap((input) => [...input.files]);
          if (files.length !== 1 || files[0].size > 10 * 1024 * 1024 || !crypto.subtle) return "";
          const bytes = await files[0].arrayBuffer();
          return [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))]
            .map((byte) => byte.toString(16).padStart(2, "0")).join("");
        }).catch(() => "");
        row.unchecked_attachment = selectedDigest !== expectedDigest;
      }
      else row.read_back_diff.push({ field_id: "resume", reason: "unchecked_existing_upload" });
      await checkPortalTarget(page, portalUrl);
      const fields = await evaluatePage(page, readForm);
      if (row.uploaded_resume) {
        row.read_back_diff.push(...readBackDiff(fields, item.profile_fields || {}));
      }
      const preferences = [item.portal_defaults?.source_survey_preference ?? config.source_survey_preference]
        .flat().filter((value) => typeof value === "string" && value.trim() && !/内推|推荐人|referr/i.test(value))
        .map((value) => value.trim());
      const isSourceField = (field) => sourceQuestion.test([field.label, field.group_label, field.name].join(" "));
      const radioPriority = (field) => preferences.findIndex((preference) =>
        [field.option_label, field.option_value].some((option) => normalize(option) === normalize(preference)));
      const sourceRadios = fields.filter((field) => field.type === "radio" && isSourceField(field))
        .sort((a, b) => (radioPriority(a) + 1 || Infinity) - (radioPriority(b) + 1 || Infinity));
      const answers = new Map();
      for (const [key, value] of Object.entries(item.profile_fields || {})) {
        for (const alias of [key, ...(aliases[key] || [])]) answers.set(normalize(alias), value);
      }
      for (const [key, value] of Object.entries(item.portal_answers || {})) answers.set(normalize(key), value);
      for (const answer of item.open_answers || []) answers.set(normalize(answer.question), answer.answer);
      const overwrites = new Map(Object.entries({ ...config.overwrite_map, ...item.overwrite_map })
        .map(([key, value]) => [normalize(key), value]));
      for (const field of [...sourceRadios, ...fields.filter((entry) => !sourceRadios.includes(entry))]) {
        if (!field.visible || !field.writable || field.type === "file" ||
            field.category === "other" && !field.label) continue;
        const choice = ["checkbox", "radio"].includes(field.type);
        const context = [field.label, field.option_label, field.choice_context].join(" ");
        if (choice && (field.checked || restrictedConsent.test(context))) continue;
        const routinePrivacy = field.type === "checkbox" && privacyConsent.test(context);
        if (routinePrivacy && config.auto_accept_privacy_policy === false) continue;
        const repair = repairFor(field, overwrites);
        let value = repair.value ?? desiredValue(field, answers);
        if (value === undefined && routinePrivacy && !/不同意|拒绝|不接受|撤回|decline|disagree|opt out/i.test(context)) value = true;
        const usePreference = value === undefined && ["radio", "select", "combobox"].includes(field.type) && isSourceField(field);
        if (usePreference) {
          if (field.type === "radio" && (radioPriority(field) < 0 || /内推|推荐人|referr/i.test(field.option_label))) continue;
          value = field.type === "radio" ? preferences[radioPriority(field)] : preferences;
          if (!preferences.length) continue;
        }
        if (value == null || value === "" || (!choice && field.current && !repair.overwrite)) continue;
        const duplicates = fields.filter((other) => other.visible && other.writable &&
          other.label === field.label && other.type === field.type);
        if (duplicates.length > 1 && !["radio", "checkbox"].includes(field.type) &&
            ![field.id, field.dom_id, field.name, field.selector_hint].map(normalize).some((key) =>
              key && (answers.has(key) || overwrites.has(key)) && duplicates.filter((other) =>
                [other.id, other.dom_id, other.name, other.selector_hint].map(normalize).includes(key)).length === 1)) continue;
        await checkPortalTarget(page, portalUrl);
        const values = field.type === "select" && Array.isArray(value) && isSourceField(field)
          ? value : [value];
        for (const candidate of values) {
          const filled = field.type === "combobox" ? await setCombobox(page, field, candidate, portalUrl, usePreference)
            : await setField(page, field, candidate, repair.overwrite, usePreference);
          if (filled === "max_length_exceeded") {
            row.warnings.push({ field_id: field.id, reason: filled });
            break;
          }
          if (filled) {
            row.filled_fields.push(field.id);
            break;
          }
        }
      }
      await checkPortalTarget(page, portalUrl);
      row.unfilled_required = missingRequired(await evaluatePage(page, readForm), false);
      row.collapsed_sections_available = await evaluatePage(page, collapsedSections);
      const pendingParse = (await evaluatePage(page, portalControls)).parse;
      if (pendingParse) row.read_back_diff.push({ field_id: "resume", reason: "manual_section_present" });
      if (row.collapsed_sections_available.length) {
        row.read_back_diff.push({ field_id: "optional_sections", reason: "manual_section_present" });
      }
      const needsReview = row.unfilled_required.length || row.warnings.length ||
        row.read_back_diff.length || row.unchecked_attachment;
      row.item_status = needsReview ? "needs_manual_review" : "filled_ready_to_submit";
      row.detail = needsReview ? "Review the resume and flagged fields before submitting"
        : "Review the uploaded resume and form before submitting";
      if (needsReview) result.status = "partial";
      await checkpoint();
      if (item.proof_path && config.capture_prefill_proof === true) {
        try {
          await capturePortalProof(page, item.proof_path);
          Object.assign(row, { proof_saved: true, proof_path: item.proof_path });
        } catch {
          row.proof_saved = false;
        }
      }
    } catch (error) {
      try {
        if (page) await checkAfterError(page, error);
        if (error instanceof BrowserPause) throw error;
      } catch (blocked) {
        if (blocked.status === "auth_expired") {
          row.item_status = "needs_login";
          if (config.unattended !== true) {
            const loginPage = blocked.page || page;
            if (loginPage && item.phone && item.phone_login_origin) {
              await (async () => {
                if (webUrl(await loginPage.url()).origin === item.phone_login_origin) {
                  await prefillPortalPhone(loginPage, item.phone, item.portal_url);
                }
              })().catch(() => {});
              if (/^\+(?!86)/.test(item.phone)) row.detail = "检测到海外手机号，请切换国家区号或改用微信／邮箱登录";
            }
          }
        } else if (blocked.status === "paused_risk") row.item_status = "paused_risk";
        if (blocked.page?.label) row.page_label = blocked.page.label;
        row.detail ||= blocked.status === "auth_expired" ? "请完成官网登录" : "官网需要人工核查";
        throw blocked;
      }
      row.detail = "官网预填未完成，请检查保留页面";
      result.status = "partial";
    } finally {
      await checkpoint();
    }
  }
});
