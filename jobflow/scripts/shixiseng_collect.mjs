const shixisengOrigin = "https://www.shixiseng.com";
const shixisengJD = ".job_detail,.job-detail .job-description,.job_part .job_detail,.job-description,.job-detail-content";

async function readInternships(page) {
  return evaluatePage(page, () => {
    const cards = new Map();
    const read = (root, selector) => [...root.querySelectorAll(selector)]
      .find((el) => el.getClientRects().length)?.innerText?.trim() || "";
    for (const link of document.querySelectorAll('a[href*="/intern/inn_"]')) {
      if (!link.getClientRects().length) continue;
      const url = new URL(link.href);
      const id = url.pathname.match(/^\/intern\/(inn_[\w-]+)\/?$/)?.[1];
      if (!id || !/(^|\.)shixiseng\.com$/.test(url.hostname) || cards.has(id)) continue;
      const card = link.closest(".intern-wrap,.intern-item,.job-item,.job-card,li") || link.parentElement;
      const title = read(card, ".title a,.job-title,.intern-name,.job-name") ||
        link.innerText.trim() || link.title;
      if (!title) continue;
      cards.set(id, {
        id, url: url.origin + url.pathname, title,
        company: read(card, ".company-name,.company-title,.company-box a,.company_name"),
        city: read(card, ".city,.job-city,.location"),
        salary_text: read(card, ".day,.salary,.job-money"),
        attendance_terms: [
          read(card, ".week,.job_week,.days-per-week"),
          read(card, ".months,.month,.job_time,.duration"),
        ].filter(Boolean).join(" · "),
        published_at: read(card, "time,.publish-time,.publish_time,.refresh-time,.update-time"),
      });
    }
    return [...cards.values()];
  });
}

async function readInternship(page) {
  return evaluatePage(page, (selector) => {
    const read = (query) => [...document.querySelectorAll(query)]
      .find((el) => el.getClientRects().length)?.innerText?.trim() || "";
    const apply = [...document.querySelectorAll("a[href]")].find((el) =>
      el.getClientRects().length && /^(?:立即投递|投递简历|立即申请|申请职位)$/.test(el.innerText.trim()) &&
      /^https?:$/.test(new URL(el.href).protocol));
    return {
      job_title: read(".new_job_name,.job-name,.job-title,h1"),
      company_name: read(".com_intro .com-name,.job_com_name,.company-name,.com-name,.company-title"),
      city: read(".job_position,.job-city,.job-info .city"),
      salary_text: read(".job_money,.job-salary,.salary"),
      attendance_terms: [read(".job_week,.days-per-week"), read(".job_time,.intern-duration")]
        .filter(Boolean).join(" · "),
      published_at: read(".job_date,time,.publish-time,.publish_time,.update-time"),
      raw_jd: [...document.querySelectorAll(selector)]
        .find((el) => el.getClientRects().length)?.innerText || "",
      apply_url: apply?.href || "",
    };
  }, shixisengJD);
}

const result = {
  status: "success", records: [], pages_checked: 0, details_checked: 0,
  skipped_prefilter: 0, scopes_run: [], stop_reason: "", error: "",
};

await finishRun("jobflow-shixiseng-collect", result, async (config, task) => {
  const filters = collectorFilters(config);
  const isKnown = collectorKnownKeys(config);
  const cities = config.cities?.length ? config.cities : [""];
  const searches = rotatedQueries(config, cities.flatMap((city) =>
    (config.keywords || []).map((keyword) => ({ city, keyword, scope: "search" }))), result);
  const queryCount = searches.length;
  if (config.quick === true || config.include_feed !== false) {
    const feed = { city: "", keyword: "", scope: "recommendations" };
    if (config.quick === true) searches.unshift(feed);
    else searches.push(feed);
  }
  const seen = new Set();
  const listPage = await getWorkPage(task);
  let detailPage;
  const checkpoint = () => writeCheckpoint(config._checkpoint_path, result);
  result.coverage_complete = false;
  let queriesVisited = 0;
  let queryTruncated = false;
  for (const { city, keyword, scope, nextIndex } of searches) {
    const url = new URL("/interns", shixisengOrigin);
    if (city) url.searchParams.set("city", city);
    if (keyword) url.searchParams.set("keyword", keyword);
    const feed = scope === "recommendations";
    const quickFeed = feed && config.quick === true;
    const configuredCap = quickDetailCap(config, queryCount, feed ? config.max_feed_jobs ?? 25 : config.max_jobs_per_keyword ?? 25);
    const cap = feed ? Math.min(configuredCap, Math.floor((config.max_details_budget ?? Infinity) * 0.4)) : configuredCap;
    const pages = config.quick === true ? 1 : feed ? config.max_feed_pages ?? 4 : config.max_pages_per_keyword ?? 4;
    const listed = new Set();
    let idle = 0;
    let latest = false;
    let progressed = false;
    const detailsBefore = result.details_checked;
    if (pages <= 0 || (!quickFeed && cap <= 0)) continue;
    if (!result.scopes_run.includes(scope)) result.scopes_run.push(scope);
    try {
      for (let round = 0; round < pages && (result.details_checked - detailsBefore < cap || quickFeed && round === 0); round++) {
        if (!takeBudget(config, result, "pages")) return;
        if (round === 0) {
          await navigate(listPage, url.href);
          await sleep(500, 850);
          await checkPage(listPage);
          if (!feed || config.quick !== true) {
            latest = await clickListControl(listPage, "^(最新(?:发布|实习|职位)?|发布时间|按时间排序)$", "Sort internships by latest");
          }
        } else if (!await clickListControl(listPage, "^(下一页|加载更多|next|›|>|»)$", "Open more internship results", true)) {
          await scrollList(listPage, ".intern-list,.intern-list-container,.job-list");
        }
        await sleep(550, 1000);
        await checkPage(listPage);
        const rows = await readInternships(listPage);
        progressed = true;
        if (nextIndex !== undefined && round + 1 === pages && rows.length) queryTruncated = true;
        const newOnPage = rows.filter((card) => !listed.has(card.id) && !isKnown(card)).length;
        if (!feed && latest && Array.isArray(config.known_keys) && rows.length && newOnPage === 0) {
          for (const { id } of rows) listed.add(id);
          break;
        }
        idle = rows.some(({ id }) => !listed.has(id)) ? 0 : idle + 1;
        if (idle >= 2) break;
        for (const card of rows) {
          if (result.details_checked - detailsBefore >= cap) {
            if (nextIndex !== undefined) queryTruncated = true;
            break;
          }
          if (listed.has(card.id)) continue;
          listed.add(card.id);
          if (isKnown(card) || shouldSkipCard(card, filters).skip) {
            result.skipped_prefilter++;
            continue;
          }
          if (seen.has(card.id)) continue;
          if (!takeBudget(config, result, "details")) return;
          seen.add(card.id);
          detailPage ||= await task.newPage();
          try {
            await sleep(600, 1100);
            await navigate(detailPage, card.url);
            await sleep(400, 700);
            await checkPage(detailPage);
            const detail = await readInternship(detailPage);
            const jd = cleanMultilineText(detail.raw_jd);
            if (!jd) throw new Error("Empty internship description");
            result.records.push({
              channel: "shixiseng", source_external_id: card.id, source_url: card.url,
              company_name: detail.company_name || card.company, job_title: detail.job_title || card.title,
              city: detail.city || card.city || city, salary_text: detail.salary_text || card.salary_text,
              attendance_terms: detail.attendance_terms || card.attendance_terms,
              published_at: detail.published_at || card.published_at,
              raw_jd: detail.raw_jd, clean_full_jd: jd, employment_type: "intern",
              apply_method: "portal", apply_target: card.url, apply_url: detail.apply_url,
            });
            await checkpoint();
          } catch (error) {
            await checkAfterError(detailPage, error);
            result.status = "partial";
            result.error ||= "A Shixiseng internship detail could not be read";
          }
        }
      }

      if (!listed.size && !await evaluatePage(listPage, () => /暂无|没有找到|无搜索结果/.test(document.body.innerText))) {
        result.status = "partial";
        result.error ||= "Shixiseng listing showed no readable internship cards";
      }
    } catch (error) {
      await checkAfterError(listPage, error);
      result.status = "partial";
      result.error ||= "A Shixiseng listing could not be read";

    } finally {
      if (progressed && nextIndex !== undefined) {
        if (result.details_checked - detailsBefore >= cap) queryTruncated = true;
        result.next_query_idx = nextIndex;
        queriesVisited++;
      }
      await checkpoint();
    }
  }
  result.coverage_complete = !config.quick && !queryTruncated && queriesVisited > 0 &&
    queriesVisited === queryCount;
});
