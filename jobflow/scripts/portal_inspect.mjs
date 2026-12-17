const result = {
  status: "success", final_url: "", page_title: "", needs_login: false,
  has_resume_upload: false, upload_accept: "", fields: [], open_questions: [],
  raw_snapshot_excerpt: "", stop_reason: "", error: "",
};

await finishRun("jobflow-portal-inspect", result, async (config, task) => {
  let page = await getWorkPage(task);
  try {
    await navigate(page, config.portal_url);
    page = await waitForPortalForm(task, page);
    const fields = await evaluatePage(page, readForm);
    const upload = fields.find((field) => field.type === "file" &&
      /简历|resume|curriculum vitae|\.pdf|\.doc/i.test(field.label + " " + field.accept)) ||
      fields.find((field) => field.type === "file");
    result.has_resume_upload = Boolean(upload);
    result.upload_accept = upload?.accept || "";
    result.fields = fields.map(({ id, label, type, required, options, placeholder, max_length, selector_hint, category }) =>
      ({ id, label, type, required, options, placeholder, max_length, selector_hint, category }));
    result.open_questions = result.fields.filter(({ category }) => category === "open_question")
      .map((field, index) => ({
        id: "q" + (index + 1), question: field.label, required: field.required,
        max_length: field.max_length, selector_hint: field.selector_hint,
      }));
    const snapshot = await page.snapshot({ scope: "full_page" });
    result.raw_snapshot_excerpt = (typeof snapshot === "string" ? snapshot : JSON.stringify(snapshot)).slice(0, 5000);
    await checkPage(page);
  } finally {
    result.final_url = await page.url().catch(() => "");
    result.page_title = await page.title().catch(() => "");
  }
});
