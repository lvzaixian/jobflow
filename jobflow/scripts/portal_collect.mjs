async function applySearch(page, keyword, city) {
  const controls = await evaluatePage(page, () => {
    const visible = (node) => node.getClientRects().length && !node.disabled;
    const selectorFor = (node) => {
      if (!node) return "";
      const parts = [];
      while (node !== document.body) {
        parts.unshift(node.localName + ":nth-child(" + ([...node.parentElement.children].indexOf(node) + 1) + ")");
        node = node.parentElement;
      }
      return "body > " + parts.join(" > ");
    };
    const fields = [...document.querySelectorAll("input:not([type=hidden]),select")].filter(visible);
    const name = (el) => [el.name, el.placeholder, el.getAttribute("aria-label"),
      ...[...(el.labels || [])].map((label) => label.innerText)].join(" ");
    const city = fields.find((el) => /城市|工作地点|city|location/i.test(name(el)));
    const keyword = fields.find((el) => el !== city && /职位|岗位|搜索|关键词|keyword|position|search/i.test(name(el)));
    const button = [...document.querySelectorAll("button,[role=button],input[type=submit]")].find((el) =>
      visible(el) && /^(搜索|查找|查询|search|find jobs)$/i.test((el.innerText || el.value || el.getAttribute("aria-label") || "").trim()));
    return {
      keyword: selectorFor(keyword), city: selectorFor(city), citySelect: city?.localName === "select",
      search: selectorFor(button),
    };
  });
  let changed = false;
  if (keyword && controls.keyword) {
    await fillPage(page, controls.keyword, keyword);
    changed = true;
  }
  if (city && controls.city) {
    if (controls.citySelect) {
      await page.selectOption(controls.city, city);
    } else {
      await fillPage(page, controls.city, city);
    }
    changed = true;
  }
  if (changed && controls.search) {
    await clickObserved(page, controls.search, "Search career portal jobs");
  } else if (changed && keyword && controls.keyword) {
    await page.press(controls.keyword, "Enter");
  }
  await sleep(550, 1000);
  await checkPage(page);
  return { keyword: Boolean(controls.keyword), city: Boolean(controls.city) };
}

async function readPortal(page) {
  return evaluatePage(page, () => {
    const visible = (el) => el.getClientRects().length > 0;
    const text = (root, selector) => [...root.querySelectorAll(selector)].find(visible)?.innerText.trim() || "";
    const rows = [...document.querySelectorAll("a[href], [data-job-url], [data-detail-url]")].flatMap((el) => {
      const href = el.href || el.dataset.jobUrl || el.dataset.detailUrl;
      let url;
      try { url = new URL(href, location.href); } catch { return []; }
      if (!visible(el) || !/^https?:$/.test(url.protocol) || url.href === location.href) return [];
      const card = el.closest(".job-item,.job-card,.position-item,.position-card,.recruit-item,[data-job-id],li,tr") || el;
      const identifier = url.searchParams.get("jobId") || url.searchParams.get("positionId") ||
        url.searchParams.get("requisitionId") || url.searchParams.get("postId");
      const detailPath = /\/(?:job(?:s|detail|_detail)?|position(?:s|detail)?|requisition(?:s)?|postdetail|recruitment)(?:\/detail)?\/[^/?#]+/i;
      if (!identifier && !detailPath.test(url.pathname + url.hash) &&
          !el.matches("[data-job-url],[data-detail-url]") && !card.matches("[data-job-id]")) return [];
      if (/\/(?:apply|login|search|category)(?:[/#?]|$)/i.test(url.pathname + url.hash)) return [];
      const title = text(card, ".job-title,.position-title,.name,.title,h2,h3,h4") ||
        (el.innerText || el.getAttribute("aria-label") || "").trim().split("\n")[0];
      return title ? [{
        url: url.href, identifier: card.dataset.jobId || identifier || "",
        title, city: text(card, ".job-location,.job-city,.location,.city,[data-location]"),
        jd: text(card, ".job-description,.position-description,[itemprop=description]"),
      }] : [];
    });
    const next = [...document.querySelectorAll("a[rel=next],button,a,[role=button]")].find((el) =>
      visible(el) && !el.disabled && !el.matches(".disabled,[aria-disabled=true]") &&
      (el.matches("[rel=next],.btn-next") || /^(下一页|next|load more|加载更多)$/i.test(
        (el.getAttribute("aria-label") || el.innerText).trim())));
    const parts = [];
    for (let node = next; node && node !== document.body; node = node.parentElement) {
      parts.unshift(node.localName + ":nth-child(" + ([...node.parentElement.children].indexOf(node) + 1) + ")");
    }
    const jd = text(document, '[itemprop=description],.job-description,.position-description,.job-detail-content,.job-detail .content,.jd-content,.job-detail-description');
    const apply = [...document.querySelectorAll("a[href]")].find((el) => visible(el) &&
      /^(投递|立即投递|申请|立即申请|申请职位|apply|apply now)$/i.test(el.innerText.trim()));
    return {
      rows, next: parts.length ? "body > " + parts.join(" > ") : "", jd,
      title: text(document, "h1,.job-title,.position-title"),
      city: text(document, '[itemprop=jobLocation],.job-location,.job-city,.position-location'),
      apply: apply?.href || "",
      empty: /暂无(?:相关)?职位|没有(?:找到|符合).{0,8}职位|no (?:matching )?(?:jobs|positions)/i.test(document.body.innerText),
    };
  });
}

function portalId(target, row) {
  const url = new URL(row.url);
  return (target.company_id || url.hostname) + ":" + (row.identifier || url.pathname + url.search + url.hash);
}

function keywordKey(text) {
  return text.toLowerCase().replace(/[^\p{L}\p{N}+#]/gu, "");
}

function uniqueQueries(values, key) {
  const queries = new Map();
  for (const value of values?.length ? values : [""]) {
    const text = String(value).normalize("NFKC").trim().replace(/\s+/g, " ");
    if (!queries.has(key(text))) queries.set(key(text), text);
  }
  return [...queries.values()];
}

const result = { status: "success", pages_checked: 0, details_checked: 0, stop_reason: "", error: "", records: [] };

await finishRun("jobflow-portal-collect", result, async (config, task) => {
  const known = new Set((config.known_external_ids || []).map(String));
  const seen = new Set();
  const searched = new Set();
  const listingPage = await getWorkPage(task);
  let detailPage;

  const targets = config.targets || [];
  const cursor = Number.isSafeInteger(config.start_company_index) && config.start_company_index >= 0
    ? config.start_company_index : 0;
  const start = targets.length ? cursor % targets.length : 0;
  result.coverage_complete = false;
  let truncated = false;
  for (let offset = 0; offset < targets.length; offset++) {
    const index = (start + offset) % targets.length;
    const target = targets[index];
    let progressed = false;
    let companyPages = 0;
    try {
      let count = 0;
      const maxItems = target.max_items ?? 20;
      const maxPages = target.max_pages ?? 6;
      if (maxPages <= 0 || maxItems <= 0) { truncated = true; continue; }
      const keywords = uniqueQueries(target.keywords, keywordKey);
      const cityKey = (text) => text.toLowerCase().replace(/市$/, "");
      const cities = uniqueQueries(target.cities, cityKey);
      for (const keyword of keywords) {
        for (const city of cities) {
          if (count >= maxItems || companyPages >= maxPages) { truncated = true; break; }
          const queryKey = JSON.stringify([target.company_id || target.company_name, target.url,
            keywordKey(keyword), cityKey(city)]);
          if (searched.has(queryKey)) continue;
          searched.add(queryKey);
          if (!takeBudget(config, result, "pages")) return;
          try {
            await navigate(listingPage, target.url);
            await sleep(350, 650);
            const filters = await applySearch(listingPage, keyword, city);
            let previous = "";
            while (companyPages < maxPages && count < maxItems) {
              const listing = await readPortal(listingPage);
              progressed = true;
              companyPages++;
              const rows = listing.jd && listing.title && !listing.rows.length
                ? [{ url: await listingPage.url(), title: listing.title, city: listing.city, jd: listing.jd, apply: listing.apply }]
                : listing.rows;
              const signature = rows.map((row) => row.url).join("\n");
              if (!signature || signature === previous) {
                if (!listing.empty) {
                  result.status = "partial";
                  result.error ||= "An official portal listing was unreadable or did not advance";
                }
                break;
              }
              previous = signature;
              for (const row of rows) {
                if (count >= maxItems) break;
                const id = portalId(target, row);
                if (known.has(id) || known.has(row.identifier) || known.has(row.url) || seen.has(id)) continue;
                let detail = { jd: row.jd, city: row.city, apply: row.apply };
                try {
                  if (!row.jd || !row.city || (keyword && !filters.keyword)) {
                    if (!takeBudget(config, result, "details")) return;
                    detailPage ||= await task.newPage();
                    await sleep(650, 1250);
                    await navigate(detailPage, row.url);
                    await sleep(350, 650);
                    await checkPage(detailPage);
                    detail = await readPortal(detailPage);
                  }
                  const jd = cleanMultilineText(detail.jd || row.jd);
                  const location = detail.city || row.city;
                  if (city && !filters.city && !location.includes(city)) continue;
                  if (keyword && !filters.keyword && !(row.title + "\n" + jd).toLowerCase().includes(keyword.toLowerCase())) continue;
                  if (!jd) throw new Error("No readable description");
                  let applyTarget = row.url;
                  try { if (detail.apply) applyTarget = webUrl(detail.apply).href; } catch { /* use detail URL */ }
                  result.records.push({
                    channel: "official_portal_ego", source_external_id: id, source_url: row.url,
                    company_name: target.company_name || "", job_title: detail.title || row.title,
                    clean_full_jd: jd, city: location, apply_method: "portal", apply_target: applyTarget,
                  });
                  seen.add(id);
                  count++;
                  await writeCheckpoint(config._checkpoint_path, result);
                } catch (error) {
                  if (detailPage) await checkAfterError(detailPage, error);
                  if (error instanceof BrowserPause) throw error;
                  result.status = "partial";
                  result.error ||= "An official portal job detail could not be read";
                }
              }
              if ((listing.next && companyPages >= maxPages) || count >= maxItems) truncated = true;
              if (!listing.next || companyPages >= maxPages || count >= maxItems) break;
              if (!takeBudget(config, result, "pages")) return;
              await clickObserved(listingPage, listing.next, "Open next portal results");
              await sleep(550, 1000);
              await checkPage(listingPage);
            }
          } catch (error) {
            await checkAfterError(listingPage, error);
            result.status = "partial";
            result.error ||= "An official portal target could not be read";
          }
        }
      }
    } finally {
      if (progressed) result.next_query_idx = (index + 1) % targets.length;
      await writeCheckpoint(config._checkpoint_path, result);
    }
  }
  result.coverage_complete = targets.length > 0 && !truncated && result.status === "success";
});
