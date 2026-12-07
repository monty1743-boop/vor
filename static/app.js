const CT = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/Chicago",
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
  timeZoneName: "short",
});

const SAFE_HOSTS = new Set([
  "web.archive.org",
  "index.commoncrawl.org",
  "twitter.com",
  "www.twitter.com",
  "x.com",
  "www.x.com",
  "www.google.com",
  "www.bing.com",
  "yandex.com",
  "propertytax.peoriacounty.gov",
  "tazewellil.devnetwedge.com",
  "woodfordil.devnetwedge.com",
  "mcleanil.devnetwedge.com",
  "www.peoriacounty.gov",
  "publicaccess.mcleancountyil.gov",
  "www.idoc.state.il.us",
  "idoc.illinois.gov",
  "sheriff.tazewell-il.gov",
  "portal-ilpeoria.tylertech.cloud",
  "portal-iltazewell.tylertech.cloud",
  "www.woodford-county.org",
  "apps.ilsos.gov",
  "sor.isp.illinois.gov",
  "online-dfpr.micropact.com",
  "www.mcleancountyil.gov",
  "www.instagram.com",
  "www.facebook.com",
  "www.linkedin.com",
  "www.tiktok.com",
  "www.youtube.com",
  "slack.com",
  "discord.com",
  "t.me",
  "www.nursys.com",
  "www.cem.va.gov",
  "www.gravelocator.cem.va.gov",
  "beta.ptb.illinois.gov",
  "www.ptb.illinois.gov",
]);

function defaultForm() {
  return {
    keywords_all: "",
    keywords_any: "",
    exact_phrase: "",
    exclude: "",
    date_start: "",
    date_end: "",
    chunk_size: "weekly",
    latitude: "",
    longitude: "",
    radius: "",
    radius_unit: "mi",
    from_handles: "",
    to_handles: "",
    mention_handles: "",
    exclude_retweets: true,
    replies_only: false,
    has_media: false,
    include_links: false,
    search_x: false,
    search_wayback: false,
    search_commoncrawl: false,
    archive_handles: "",
    archive_keywords: "",
    scan_html: false,
    record_last: "",
    record_first: "",
    record_house: "",
    record_street: "",
  };
}

function defaultFilters() {
  return {
    q: "",
    regex: false,
    handle: "",
    bio_q: "",
    location_q: "",
    date_from: "",
    date_to: "",
    conversation_id: "",
    min_replies: "",
    min_likes: "",
    min_llm_score: "",
    sort: "newest",
  };
}

function utcDay(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return 0;
  return Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate());
}

function messageFrom(data, fallback) {
  const detail = data && data.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => item.msg || "Check that field.").join(" ");
  }
  return fallback;
}

function vor() {
  return {
    auth: { signed_in: false, configured: false, saved_at: null },
    pane: "query",
    tab: "review",
    form: defaultForm(),
    previewText: "",
    useRaw: false,
    showIssues: false,
    preview: { query: "", chunks: [], warnings: [], errors: [] },
    previewToken: 0,
    previewTimer: null,
    filterTimer: null,
    submitting: false,
    seeding: false,
    jobs: [],
    activeId: null,
    job: null,
    results: [],
    total: 0,
    threads: {},
    handleCount: 0,
    filters: defaultFilters(),
    loadingResults: false,
    banner: "",
    bannerKind: "ok",
    confirmDelete: false,
    llmPrompt: "Score 0–5 how relevant this tweet is to the Graywick flood — sandbags, the levee, the river gauge, or the shelter — and name any places it mentions.",
    llmModel: "llama3.2",
    lexicalFallback: true,
    llm: null,
    ollama: { ok: false, configured: false },
    pivotKeywords: "",
    scanHtml: false,
    handleDraft: "",
    handlesDirty: false,
    hits: [],
    pivotRuns: [],
    sweeping: false,
    recordLast: "",
    recordFirst: "",
    recordHouse: "",
    recordStreet: "",
    recordSearching: false,
    recordRun: null,
    recordHits: [],
    dorks: [],
    originMs: 0,
    spanDays: 0,
    startDay: 0,
    endDay: 0,
    sliderMoved: false,
    boundsJob: null,
    rawOpen: null,
    rawText: "",

    async init() {
      this.form = this.loadForm();
      await this.loadAuth();
      await this.refreshPreview();
      await this.refreshJobs();
      this.loadOllama();
      this._timer = setInterval(() => this.poll(), 1500);
    },

    async api(path, options = {}) {
      const opts = { ...options, headers: { ...(options.headers || {}) } };
      if (opts.body && typeof opts.body !== "string") {
        opts.headers["content-type"] = "application/json";
        opts.body = JSON.stringify(opts.body);
      }
      const response = await fetch(path, opts);
      const text = await response.text();
      let data = null;
      if (text) {
        try {
          data = JSON.parse(text);
        } catch {
          data = { detail: text.slice(0, 240) };
        }
      }
      if (!response.ok) {
        const error = new Error(messageFrom(data, response.statusText));
        error.reason = data && data.reason;
        error.status = response.status;
        throw error;
      }
      return data;
    },

    setBanner(text, kind) {
      this.banner = text;
      this.bannerKind = kind || "ok";
    },

    async loadAuth() {
      try {
        this.auth = await this.api("/api/auth/status");
      } catch {
        this.auth = { signed_in: false, configured: false, saved_at: null };
      }
    },

    ollamaNote() {
      if (!this.ollama.configured) {
        return "Ollama is not configured. Add OLLAMA_HOST to systems.env when you want model scores.";
      }
      if (this.ollama.ok) return "Ollama is reachable.";
      return "Ollama is configured in systems.env but is not answering.";
    },

    async loadOllama() {
      try {
        this.ollama = await this.api("/api/llm/health");
      } catch {
        this.ollama = { ok: false };
      }
    },

    loadForm() {
      try {
        const saved = sessionStorage.getItem("vor.form.v2");
        if (!saved) return defaultForm();
        return { ...defaultForm(), ...JSON.parse(saved) };
      } catch {
        return defaultForm();
      }
    },

    saveForm() {
      try {
        sessionStorage.setItem("vor.form.v2", JSON.stringify(this.form));
      } catch {
        /* private mode */
      }
    },

    previewPayload() {
      return { ...this.form, use_raw: this.useRaw, raw_query: this.useRaw ? this.previewText : "" };
    },

    touchField() {
      this.useRaw = false;
      this.showIssues = true;
      this.saveForm();
      this.schedulePreview();
    },

    onPreviewInput() {
      this.useRaw = true;
      this.showIssues = true;
      this.schedulePreview();
    },

    resetPreview() {
      this.useRaw = false;
      this.schedulePreview();
    },

    schedulePreview() {
      clearTimeout(this.previewTimer);
      this.previewTimer = setTimeout(() => this.refreshPreview(), 200);
    },

    async refreshPreview() {
      const token = ++this.previewToken;
      try {
        const data = await this.api("/api/query/preview", { method: "POST", body: this.previewPayload() });
        if (token !== this.previewToken) return;
        this.preview = data;
        if (!this.useRaw) this.previewText = data.query || "";
      } catch (error) {
        if (token === this.previewToken) this.setBanner(error.message, "bad");
      }
    },

    async copyQuery() {
      try {
        await navigator.clipboard.writeText(this.previewText || "");
        this.setBanner("Query copied.", "ok");
      } catch {
        this.setBanner("Select the query and copy it from the box.", "bad");
      }
    },

    captureBusy() {
      return this.jobs.some((job) => job.status === "running" || job.status === "paused");
    },

    runPlan() {
      const parts = [];
      if (String(this.form.record_last || "").trim()) parts.push("public records");
      if (this.form.search_wayback) parts.push("Wayback");
      if (this.form.search_commoncrawl) parts.push("Common Crawl");
      if (this.form.search_x) parts.push("posts on X");
      if (!parts.length) return "Enter a last name, check an archive, or include posts on X.";
      return "This gathers " + parts.join(", ") + " for review.";
    },

    async runSearch() {
      this.showIssues = true;
      if (this.preview.errors && this.preview.errors.length) {
        this.setBanner(this.preview.errors[0], "bad");
        return;
      }
      this.submitting = true;
      this.sweeping = !!(this.form.search_wayback || this.form.search_commoncrawl);
      this.recordSearching = !!String(this.form.record_last || "").trim();
      try {
        const job = await this.api("/api/jobs", { method: "POST", body: this.previewPayload() });
        this.setBanner(this.runPlan(), "ok");
        this.pane = "results";
        this.tab = "review";
        await this.refreshJobs();
        await this.selectJob(job.id);
      } catch (error) {
        this.sweeping = false;
        this.recordSearching = false;
        this.setBanner(error.message, "bad");
      } finally {
        this.submitting = false;
      }
    },

    async loadSample() {
      this.seeding = true;
      try {
        const job = await this.api("/api/demo/seed", { method: "POST" });
        const untouched = !String(this.form.keywords_all || "").trim()
          && !String(this.form.keywords_any || "").trim()
          && !String(this.form.exact_phrase || "").trim()
          && !this.form.date_start;
        if (untouched) this.applyConfig(job.config || {});
        this.pane = "results";
        this.tab = "corpus";
        await this.refreshJobs();
        await this.selectJob(job.id);
        this.setBanner("Graywick sample loaded. The town is fictional.", "ok");
      } catch (error) {
        this.setBanner(error.message, "bad");
      } finally {
        this.seeding = false;
      }
    },

    applyConfig(config) {
      const next = defaultForm();
      for (const key of Object.keys(next)) {
        if (config[key] !== undefined && config[key] !== null) next[key] = config[key];
      }
      this.form = next;
      this.useRaw = false;
      this.saveForm();
      this.refreshPreview();
    },

    loadQuery() {
      if (!this.job) return;
      this.applyConfig(this.job.config || {});
      this.pane = "query";
      this.showIssues = true;
    },

    async refreshJobs() {
      try {
        const data = await this.api("/api/jobs");
        this.jobs = data.jobs || [];
      } catch (error) {
        this.setBanner(error.message, "bad");
      }
    },

    async selectJob(id) {
      this.activeId = id;
      this.confirmDelete = false;
      this.handlesDirty = false;
      this.boundsJob = null;
      this.rawOpen = null;
      this.filters = defaultFilters();
      this.sliderMoved = false;
      await this.refreshStatus();
      await this.loadResults();
      await this.refreshPivot();
      await this.refreshDorks();
      await this.refreshRecords();
    },

    pdfHref() {
      if (!this.activeId || typeof window === "undefined") return "";
      const url = new URL(`/api/jobs/${this.activeId}/export`, window.location.origin);
      url.searchParams.set("format", "pdf");
      return url.toString();
    },

    async refreshStatus() {
      if (!this.activeId) return;
      const previous = this.job && this.job.status;
      try {
        this.job = await this.api(`/api/jobs/${this.activeId}/status`);
      } catch (error) {
        this.job = null;
        this.setBanner(error.message, "bad");
        return;
      }
      if ((previous === "running" || previous === "paused") && this.job && this.job.status === "completed") {
        this.setBanner("Search finished. The PDF link is under the status line.", "ok");
      }
    },

    async poll() {
      const busy = this.job && (this.job.status === "running" || this.job.status === "paused");
      if (busy || this.sweeping || this.recordSearching) {
        await this.refreshStatus();
        await this.refreshJobs();
        await this.loadResults({ silent: true });
        if (busy || this.sweeping) await this.refreshPivot();
        if (busy || this.recordSearching) await this.refreshRecords();
      }
      if (this.llm && this.llm.status === "running") await this.refreshLlm();
      if (this.sweeping) {
        await this.refreshPivot();
        if (!this.pivotRuns.some((run) => run.status === "running")) this.sweeping = false;
      }
      if (this.recordSearching) {
        await this.refreshRecords();
        if (!this.recordRun || this.recordRun.status !== "running") this.recordSearching = false;
      }
    },

    filterParams() {
      const params = new URLSearchParams();
      const add = (key, value) => {
        if (value !== undefined && value !== null && String(value).trim() !== "") params.set(key, String(value).trim());
      };
      add("q", this.filters.q);
      if (this.filters.regex) params.set("mode", "regex");
      add("handle", this.filters.handle);
      add("bio_q", this.filters.bio_q);
      add("location_q", this.filters.location_q);
      if (this.sliderMoved) {
        add("date_from", this.filters.date_from);
        add("date_to", this.filters.date_to);
      }
      add("conversation_id", this.filters.conversation_id);
      add("min_replies", this.filters.min_replies);
      add("min_likes", this.filters.min_likes);
      add("min_llm_score", this.filters.min_llm_score);
      if (this.filters.sort && this.filters.sort !== "newest") add("sort", this.filters.sort);
      return params;
    },

    scheduleFilter() {
      clearTimeout(this.filterTimer);
      this.filterTimer = setTimeout(() => this.applyFilters(), 280);
    },

    async applyFilters() {
      clearTimeout(this.filterTimer);
      await this.loadResults();
      if (this.tab === "archive") this.refreshDorks();
    },

    async loadResults({ silent = false, append = false } = {}) {
      if (!this.activeId) return;
      if (!silent) this.loadingResults = true;
      const params = this.filterParams();
      const limit = append ? 40 : Math.max(40, silent ? this.results.length || 40 : 40);
      params.set("limit", String(limit));
      params.set("offset", String(append ? this.results.length : 0));
      try {
        const data = await this.api(`/api/jobs/${this.activeId}/results?${params}`);
        this.total = data.total;
        this.results = append ? this.results.concat(data.tweets || []) : data.tweets || [];
        this.threads = data.threads || {};
        this.handleCount = data.handle_count || 0;
        if (!this.handlesDirty) {
          this.handleDraft = (data.handles || []).map((item) => item.handle).join(" ");
        }
        this.syncBounds(data.bounds);
        if (data.llm && !(this.llm && this.llm.status === "running" && data.llm.status !== "running")) {
          this.llm = data.llm;
        }
      } catch (error) {
        if (!silent) this.setBanner(error.message, "bad");
      } finally {
        this.loadingResults = false;
      }
    },

    async loadMore() {
      await this.loadResults({ append: true });
    },

    clearFilters() {
      this.filters = defaultFilters();
      this.sliderMoved = false;
      this.startDay = 0;
      this.endDay = this.spanDays;
      this.applyFilters();
    },

    filterHandle(handle) {
      this.filters.handle = handle;
      this.filters.conversation_id = "";
      this.tab = "corpus";
      this.applyFilters();
    },

    filterLocation(location) {
      this.filters.location_q = location;
      this.filters.conversation_id = "";
      this.applyFilters();
    },

    openThread(id) {
      this.filters.conversation_id = String(id);
      this.applyFilters();
    },

    clearThread() {
      this.filters.conversation_id = "";
      this.applyFilters();
    },

    syncBounds(bounds) {
      if (!bounds || !bounds.date_min || !bounds.date_max) {
        this.spanDays = 0;
        return;
      }
      const origin = utcDay(bounds.date_min);
      const span = Math.max(0, Math.round((utcDay(bounds.date_max) - origin) / 86400000));
      this.originMs = origin;
      if (this.boundsJob !== this.activeId) {
        this.spanDays = span;
        this.startDay = 0;
        this.endDay = span;
        this.sliderMoved = false;
        this.boundsJob = this.activeId;
        return;
      }
      this.spanDays = span;
      if (this.endDay > span) this.endDay = span;
      if (this.startDay > this.endDay) this.startDay = this.endDay;
    },

    onSlider() {
      if (this.startDay > this.endDay) {
        const hold = this.startDay;
        this.startDay = this.endDay;
        this.endDay = hold;
      }
      this.sliderMoved = true;
      this.filters.date_from = this.dayString(this.startDay);
      this.filters.date_to = this.dayString(this.endDay);
      this.scheduleFilter();
    },

    dayString(offset) {
      if (!this.originMs) return "";
      return new Date(this.originMs + Number(offset) * 86400000).toISOString().slice(0, 10);
    },

    fillStyle() {
      if (!this.spanDays) return "left:0;width:100%";
      const left = (this.startDay / this.spanDays) * 100;
      const width = Math.max(0, ((this.endDay - this.startDay) / this.spanDays) * 100);
      return `left:${left}%;width:${width}%`;
    },

    formatCT(iso) {
      if (!iso) return "";
      const date = new Date(iso);
      if (Number.isNaN(date.getTime())) return iso;
      return CT.format(date);
    },

    pct() {
      if (!this.job || !this.job.chunks_total) return 0;
      return Math.min(100, Math.round((this.job.chunks_done / this.job.chunks_total) * 100));
    },

    safeUrl(url) {
      try {
        const parsed = new URL(url);
        if (parsed.protocol === "http:" && parsed.hostname === "inmates.bluhorse.com") return url;
        if (parsed.protocol !== "https:") return "";
        return SAFE_HOSTS.has(parsed.hostname) ? url : "";
      } catch {
        return "";
      }
    },

    scoreLabel(tweet) {
      const kind = tweet.llm_scorer === "ollama" ? "Ollama" : "word overlap";
      return `${tweet.llm_score}/5 · ${kind}. ${tweet.llm_reason || ""}`;
    },

    exportFile(format) {
      if (!this.activeId) return;
      const params = this.filterParams();
      params.set("format", format);
      const link = document.createElement("a");
      link.href = `/api/jobs/${this.activeId}/export?${params}`;
      document.body.appendChild(link);
      link.click();
      link.remove();
    },

    async openRaw(tweet) {
      if (this.rawOpen === tweet.tweet_id) {
        this.rawOpen = null;
        return;
      }
      try {
        const data = await this.api(`/api/jobs/${this.activeId}/tweets/${tweet.tweet_id}`);
        this.rawText = JSON.stringify(data.raw_json, null, 2);
        this.rawOpen = tweet.tweet_id;
      } catch (error) {
        this.setBanner(error.message, "bad");
      }
    },

    async pause() {
      await this._jobAction("pause");
    },
    async resume() {
      await this._jobAction("resume");
    },
    async stop() {
      await this._jobAction("stop");
    },
    async _jobAction(action) {
      try {
        this.job = await this.api(`/api/jobs/${this.activeId}/${action}`, { method: "POST" });
        await this.refreshJobs();
      } catch (error) {
        this.setBanner(error.message, "bad");
      }
    },
    async remove() {
      try {
        await this.api(`/api/jobs/${this.activeId}`, { method: "DELETE" });
        this.activeId = null;
        this.job = null;
        this.results = [];
        this.confirmDelete = false;
        await this.refreshJobs();
      } catch (error) {
        this.setBanner(error.message, "bad");
      }
    },

    async startLlm() {
      if (!this.results.length) {
        this.setBanner("Nothing on screen to score.", "bad");
        return;
      }
      const tweetIds = this.results.slice(0, 30).map((tweet) => tweet.tweet_id);
      this.llm = { status: "running", done: 0, total: tweetIds.length, scorer: "", error: "" };
      try {
        await this.api(`/api/jobs/${this.activeId}/llm-filter`, {
          method: "POST",
          body: {
            prompt: this.llmPrompt,
            model: this.llmModel || "llama3.2",
            lexical_fallback: this.lexicalFallback,
            tweet_ids: tweetIds,
          },
        });
      } catch (error) {
        this.llm = { status: "error", error: error.message, done: 0, total: 0 };
        this.setBanner(error.message, "bad");
      }
    },

    llmLabel() {
      if (!this.llm || !this.llm.status || this.llm.status === "idle") return "";
      const scorer = this.llm.scorer ? ` · ${this.llm.scorer}` : "";
      const error = this.llm.error ? ` · ${this.llm.error}` : "";
      return `${this.llm.status} ${this.llm.done || 0}/${this.llm.total || 0}${scorer}${error}`;
    },

    async refreshLlm() {
      if (!this.activeId) return;
      try {
        const data = await this.api(`/api/jobs/${this.activeId}/llm-filter/status`);
        if (this.llm && this.llm.status === "running" && (!data || data.status === "idle")) return;
        const wasRunning = this.llm && this.llm.status === "running";
        this.llm = data;
        if (wasRunning && data.status && data.status !== "running") {
          await this.loadResults({ silent: true });
          if (data.error) this.setBanner(data.error, "bad");
        }
      } catch (error) {
        this.setBanner(error.message, "bad");
      }
    },

    async showTab(tab) {
      this.tab = tab;
      if (tab === "archive" && this.activeId) {
        await this.refreshPivot();
        await this.refreshDorks();
      }
      if (tab === "records" && this.activeId) await this.refreshRecords();
    },

    onHandleDraft() {
      this.handlesDirty = true;
      clearTimeout(this._dorkTimer);
      this._dorkTimer = setTimeout(() => this.refreshDorks(), 300);
    },

    async startSweep(source) {
      this.sweeping = true;
      try {
        await this.api(`/api/jobs/${this.activeId}/pivot/${source}`, {
          method: "POST",
          body: {
            handles: this.handleDraft,
            keywords: this.pivotKeywords,
            scan_html: this.scanHtml,
            date_from: this.sliderMoved ? this.filters.date_from : "",
            date_to: this.sliderMoved ? this.filters.date_to : "",
          },
        });
        await this.refreshPivot();
      } catch (error) {
        this.sweeping = false;
        this.setBanner(error.message, "bad");
      }
    },

    async refreshPivot() {
      if (!this.activeId) return;
      try {
        const data = await this.api(`/api/jobs/${this.activeId}/pivot/status`);
        this.pivotRuns = data.runs || [];
        this.hits = data.hits || [];
      } catch (error) {
        this.setBanner(error.message, "bad");
      }
    },

    async startRecords() {
      this.recordSearching = true;
      this.banner = "";
      try {
        await this.api(`/api/jobs/${this.activeId}/records`, {
          method: "POST",
          body: {
            last: this.recordLast,
            first: this.recordFirst,
            house: this.recordHouse,
            street: this.recordStreet,
          },
        });
        await this.refreshRecords();
      } catch (error) {
        this.recordSearching = false;
        this.setBanner(error.message, "bad");
      }
    },

    recordLabel() {
      if (!this.recordRun) return "";
      const message = this.recordRun.message ? ` · ${this.recordRun.message}` : "";
      return `${this.recordRun.status} · ${this.recordRun.query_text || ""} · ${this.recordRun.done || 0}/${this.recordRun.total || 0}${message}`;
    },

    async refreshRecords() {
      if (!this.activeId) return;
      try {
        const data = await this.api(`/api/jobs/${this.activeId}/records/status`);
        this.recordRun = data.run;
        this.recordHits = data.hits || [];
      } catch (error) {
        this.setBanner(error.message, "bad");
      }
    },

    async refreshDorks() {
      if (!this.activeId) return;
      const params = this.filterParams();
      if (this.handlesDirty && this.handleDraft.trim()) params.set("handles", this.handleDraft);
      try {
        const data = await this.api(`/api/jobs/${this.activeId}/dorks?${params}`);
        this.dorks = data.links || [];
      } catch (error) {
        this.setBanner(error.message, "bad");
      }
    },
  };
}
