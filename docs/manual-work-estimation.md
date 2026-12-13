# Estimating manual hours and labour cost per business process

Research note, 13 December 2026. It answers one question: how can the app estimate, from public information
only, how many hours a business spends on an operation by hand (or in spreadsheets, or in non-AI software), and
what that labour costs, in a way that is traceable and honest about uncertainty?

Every figure below has an inline link to where it came from. A source marked "(via search summary)" could not be
opened directly (blocked, paywalled or timing out). Its figure comes from a search engine's summary of the page,
so check it before quoting it to anyone. Numbers that no source provides are marked **UNSOURCED** and are only
there to show how the formula works.

---

## 1. Summary: the recommended framework

1. **Name the operation as a unit of work with a volume.** Examples: "one client's year-end document set", "one
   freight quote", "one supplier invoice", "one month-end close". This is the time-driven activity-based costing
   (TDABC) approach: cost a process as *units × time per unit × cost per unit of time*. It needs only two
   estimated inputs per activity ([Kaplan & Anderson, via HBS Working Knowledge](https://www.library.hbs.edu/working-knowledge/rethinking-activity-based-costing)).
2. **Get the volume from the company's own public words.** Client counts on the website, volumes in job posts
   ("process 300 invoices a month") and service lines. Use headcount only as a fallback or a cross-check.
3. **Never present minutes per unit as fact.** No public dataset measures minutes per unit for SME back-office
   tasks. Work measurement (time study, work sampling, MTM/MOST), process mining and task mining all need on-site
   observation or the company's own system logs (section 3). So the unit time is either (a) stated by the company,
   (b) a first-party benchmark with its publisher named, or (c) a range the app labels as an assumption and turns
   into a question for the prospect.
4. **Price the hour with official statistics.** Map the work to an O*NET occupation and task. Take that
   occupation's median hourly wage from BLS OEWS (UK: ONS ASHE). Load it with the BLS ECEC benefits ratio for the
   firm's size class, and use the HHS default ×2 (benefits plus overhead) only as the upper bound
   ([ECEC Table 6](https://www.bls.gov/news.release/ecec.t06.htm);
   [HHS 2025 standard values](https://aspe.hhs.gov/sites/default/files/documents/639756a60fbe7e51786bcec176ad52f1/Standard-RIA-Values-2025.pdf)).
5. **Report low / likely / high and name the input that drives the range.** If the volume or the occupation is
   unknown, or no wage data exists for the country, say so instead of giving a number. Treat automation-exposure
   research (McKinsey, Frey & Osborne, Eloundou et al.) as context on which tasks *could* change. Never use it as a
   "you will save X%" multiplier.

---

## 2. The formula

### 2.1 Volume-driven (preferred)

```
hours_per_month = volume_per_month × minutes_per_unit ÷ 60
cost_per_month  = hours_per_month × loaded_hourly_rate
loaded_hourly_rate = median_hourly_wage(occupation, industry, area) × load_multiplier
```

This is the TDABC structure. Kaplan and Anderson estimate a **capacity cost rate** (cost of supplying capacity ÷
practical capacity) and a **unit time** per activity, then multiply the two. In their worked example a department
costs $560,000 a quarter with 28 front-line staff and about 700,000 practical minutes, giving $0.80 a minute.
Processing an order takes 8 minutes, so it costs $6.40
([HBS Working Knowledge excerpt](https://www.library.hbs.edu/working-knowledge/rethinking-activity-based-costing)).
Three of their statements matter here:

- Practical capacity is "80 percent to 85 percent of theoretical full capacity" for people (same source).
- Unit times "can be obtained through interviews with employees or by direct observation", and the aim is to be
  "approximately right, say within 5 percent to 10 percent of the actual number, rather than precise" (same
  source). This is a target, not a measured accuracy, and it assumes access to the people doing the work.
- Time equations "handle complexity by simply adding terms with Boolean logic". For example, an order takes longer
  if it is a custom order rather than a standard one
  ([HBS Working Knowledge, Kaplan](https://www.library.hbs.edu/working-knowledge/adding-time-to-activity-based-costing)).
  For the app, this means splitting a unit into a base time plus conditional extras (for example "+ chase
  reminder if documents are late") rather than using one flat figure.

The original article is Kaplan & Anderson, "Time-Driven Activity-Based Costing", *Harvard Business Review*,
November 2004 ([HBR](https://hbr.org/2004/11/time-driven-activity-based-costing), paywalled; the summary says it
relies "on informed managerial estimates rather than on employee surveys"). The working paper is on
[SSRN](https://papers.ssrn.com/abstract=485443) and the book is *Time-Driven Activity-Based Costing* (HBR Press,
2007; [publisher listing](https://www.oreilly.com/library/view/time-driven-activity-based-costing/9781422163566/)).
The full article text was not read for this note. The quotes above come from the HBS excerpt.

### 2.2 Headcount-driven (fallback and cross-check)

```
hours_per_month = staff_doing_the_task × share_of_their_time_on_it × productive_hours_per_month
productive_hours_per_month = 2,080 ÷ 12 × practical_capacity (0.80–0.85)
```

- 2,080 hours is the "typical work year" OEWS uses to turn hourly wages into annual ones
  ([OEWS technical notes](https://www.bls.gov/oes/current/oes_tec.htm)).
- The 0.80–0.85 practical-capacity factor is Kaplan & Anderson's (link above). With it, one full-time person gives
  1,664–1,768 productive hours a year.
- No public source gives the *share of time* a given role spends on a given task. O*NET gives only a frequency
  category per task (yearly to hourly; section 4.1). So this path is weaker than 2.1. Use it to check that 2.1's
  result is plausible (for example, "this implies 0.2 of one person"), not as an estimate in its own right.

### 2.3 Where each input comes from

| Input | Best public source | Fallback | If missing |
|---|---|---|---|
| Volume per month | Company's own site or job posts ("we look after 300 clients", "process 300 invoices a month") | Headcount × role ratio (2.2) | Say "unknown"; ask |
| Minutes per unit | Company statement (case study, job post, interview) | First-party benchmark with publisher named (section 5.3) | Label as assumption and ask; never state as fact |
| Occupation / task | [O*NET](https://www.onetcenter.org/database.html) task statement or DWA that matches the operation | Nearest SOC occupation | Do not price |
| Hourly wage | [BLS OEWS](https://www.bls.gov/oes/) median for the occupation, in the firm's industry if published | National all-industry median | UK: [ONS ASHE](https://www.ons.gov.uk/employmentandlabourmarket/peopleinwork/earningsandworkinghours/datasets/occupation4digitsoc2010ashetable14); others: section 5.2 |
| Load multiplier | [ECEC](https://www.bls.gov/news.release/ecec.t06.htm) total compensation ÷ wages for the firm's size class | ECEC all private industry | Upper bound only: HHS ×2 |

### 2.4 Worked example: client document collection at a US accounting firm

**Scenario (hypothetical firm):** the website says the firm prepares returns for about **300** individual and
business clients. The team page shows **12** staff. The operation is the annual collection of each client's tax
documents: request, reminders, checking the set is complete, filing.

**Step 1: map to occupations.** O*NET has no task for "chase client documents". The closest statements are:

- Accountants and Auditors (13-2011.00): "Compute taxes owed and prepare tax returns…" and the work activity
  "Getting Information — Observing, receiving, and otherwise obtaining information from all relevant sources"
  ([O*NET OnLine 13-2011.00](https://www.onetonline.org/link/details/13-2011.00)).
- Bookkeeping, Accounting, and Auditing Clerks (43-3031.00): DWAs "Compile data or documentation" and "File
  documents or records" ([O*NET OnLine 43-3031.00](https://www.onetonline.org/link/details/43-3031.00)).

The mapping is a judgement call: document chasing is done by clerks in some firms and by accountants or partners
in others. That uncertainty becomes the wage range below.

**Step 2: wages (BLS OEWS, May 2025, read from the
[BLS public API](https://api.bls.gov/publicAPI/v2/timeseries/data/); datatype 08 = hourly median per
[oe.datatype](https://download.bls.gov/pub/time.series/oe/oe.datatype)):**

| Occupation | National median $/h | Median $/h in NAICS 541200 (Accounting, Tax Prep, Bookkeeping, Payroll) | National 25th–75th pct $/h |
|---|---|---|---|
| Bookkeeping, Accounting & Auditing Clerks (43-3031) | 24.36 | 23.66 | 20.92–29.55 |
| Accountants & Auditors (13-2011) | 40.23 | 39.18 | 32.22–52.80 |

(Series used: `OEUN000000000000043303108`, `OEUN000000054120043303108`, `OEUN000000000000013201108`,
`OEUN000000054120013201108`, plus datatypes 07 and 09 for the percentiles.) OEWS wages are straight-time gross
pay. They exclude overtime, nonproduction bonuses and "employer cost for supplementary benefits"
([technical notes](https://www.bls.gov/oes/current/oes_tec.htm)). OEWS also excludes the self-employed and owners
of unincorporated firms ([OEWS overview](https://www.bls.gov/oes/oes_emp.htm)), so a partner's own time has no
OEWS wage. The accountant wage stands in for it.

**Step 3: load multiplier.**

- ECEC, June 2026, private industry, establishments with 1–49 workers: total compensation $37.64/h, wages $27.88/h
  (74.1%), benefits $9.76/h (25.9%) ([ECEC Table 6](https://www.bls.gov/news.release/ecec.t06.htm)). The ratio is
  37.64 ÷ 27.88 = **1.35**.
- For comparison, the ratio is 1.43 for all private industry (46.89 ÷ 32.82;
  [ECEC news release](https://www.bls.gov/news.release/ecec.nr0.htm)) and 1.46 for office and administrative
  support occupations (36.73 ÷ 25.22; [ECEC Table 4](https://www.bls.gov/news.release/ecec.t04.htm)).
- Upper bound: HHS's default "fully loaded wage rate" multiplies pre-tax wages by 2, assuming benefits plus
  overhead (space, utilities, supplies, admin oversight) equal pre-tax wages, "when industry- or program-specific
  data are not readily available"
  ([HHS Standard Values 2025](https://aspe.hhs.gov/sites/default/files/documents/639756a60fbe7e51786bcec176ad52f1/Standard-RIA-Values-2025.pdf)).

**Step 4: minutes per client: UNSOURCED.** No public source gives this. The values 30 / 60 / 120 minutes per client
per season (all requests, reminders, checking and filing) are placeholders that show how the formula works. They
are not findings.

**Step 5: compute.**

| | Low | Likely | High |
|---|---|---|---|
| Volume (clients per year), from site | 300 | 300 | 300 |
| Minutes per client (**UNSOURCED placeholder**) | 30 | 60 | 120 |
| Hours per year | 150 | 300 | 600 |
| Hours per month if spread over a 4-month season (**UNSOURCED assumption**) | 37.5 | 75 | 150 |
| Who does it → median wage (OEWS, NAICS 541200) | Clerk $23.66 | Clerk $23.66 | Accountant $39.18 |
| Load multiplier | 1.35 (ECEC 1–49) | 1.35 (ECEC 1–49) | 2.0 (HHS default incl. overhead) |
| Loaded rate | $31.94/h | $31.94/h | $78.36/h |
| **Labour cost per year** | **≈ $4,800** | **≈ $9,600** | **≈ $47,000** |
| Implied share of one person (÷ 1,664–1,768 h) | 0.08–0.09 | 0.17–0.18 | 0.34–0.36 |

**What drives the range:**

- Minutes per client alone (rate held at $31.94) moves the cost from $4,791 to $19,166, a **4×** range.
- The rate alone (minutes held at 60) moves it from $9,583 to $23,508, a **2.5×** range.
- So the unit time drives the result, and it is also the one input with no public source. That is exactly the
  input the outreach message should ask about.
- The high end assumes the most expensive staffing and full overhead *and* the slowest unit time. Combining the
  extremes like this makes the interval wide on purpose (section 7).

**Plausibility check (2.2).** The high case is about one-third of one person's productive year, in a 12-person
firm. A vendor-sponsored survey (Canopy with CPA Practice Advisor, 2024) reported respondents averaging 9.3 hours
a week on *all* client communication ([CPA Practice Advisor](https://www.cpapracticeadvisor.com/2024/09/11/survey-results-are-in-charting-the-future-of-accounting/110324/),
via search summary). That figure covers all communication, not only document collection, so it is at most a loose
ceiling per person, not an estimate of this task.

---

## 3. Methods compared

| Method | What it measures | Data needed | Accuracy as stated by its source | Usable from public data? |
|---|---|---|---|---|
| **TDABC** (Kaplan & Anderson 2004/2007) | Cost per unit of an activity = unit time × capacity cost rate | Department cost, practical capacity, unit times from interviews or observation | Target "within 5 percent to 10 percent" — an aim, not a validated error ([HBS excerpt](https://www.library.hbs.edu/working-knowledge/rethinking-activity-based-costing)) | **Structure yes**; unit times no |
| **Stopwatch time study** | Observed time for a defined task, adjusted for pace (rating) and allowances | On-site observation of trained workers over repeated cycles | No figure found in an accessible primary source. The standard reference is the ILO's *Introduction to Work Study* (Kanawaty, 4th ed. 1992; [ILO listing](https://www.ilo.org/publications/introduction-work-study-4th-revised-edition), not read) | No |
| **Work sampling** (activity sampling) | Share of time spent on each activity, from random "snap" observations | Hundreds of random observations on site | Precision follows from binomial sampling: the 95% half-width is about 1.96·√(p(1−p)/n). For p = 0.2 and n = 400 that is ±3.9 points (arithmetic, not a source figure). Origin: Tippett, "A Snap-Reading Method of Making Time-Studies…", *J. Textile Inst. Trans.* 26(2), 1935, [doi:10.1080/19447023508661637](https://doi.org/10.1080/19447023508661637) (via search summary) | No |
| **PMTS: MTM, MOST** | Normal time built up from tabled values for basic motions | A detailed written method of the task; usually done at the workstation or from video | MOST's proponents claim ±5% at 95% confidence. Patent US 7,149,700 restates this: "within a 95% confidence that the value is within a 5% range either side of the 'true' time" ([Google Patents](https://patents.google.com/patent/US7149700B1/en)). An independent lab study (20 participants, 300 motions) found Fitts' Law estimates 22% below MOST's ([Mazareinezhad, Sekkay & Imbeau, AHFE 2024, doi:10.54941/ahfe1005157](https://doi.org/10.54941/ahfe1005157)). No MTM accuracy figure was found in an accessible primary source | No. Built for manual motion sequences; a public website does not describe the method in enough detail |
| **Process mining** | Real process flows, cycle times and variants, reconstructed from event logs | The company's system event logs (case ID, activity, timestamp) | Not an accuracy claim. It "extract[s] knowledge from event logs commonly available in today's information systems" ([IEEE Task Force Process Mining Manifesto, 2011](https://www.win.tue.nl/ieeetfpm/shared/process_mining_manifesto.html), via search summary) | No (needs internal logs) |
| **Task mining** | Desktop-level steps (clicks, keystrokes, screenshots) and repeated task patterns | An agent installed on employee PCs, with consent | Vendor docs describe capturing "screenshot and log data upon each user action (mouse click, keystroke)" and recommend 20k–70k actions per analysis ([UiPath Task Mining docs](https://docs.uipath.com/task-mining/automation-suite/2024.10/user-guide/overview), via search summary) | No (needs installed software and consent) |
| **O*NET task / DWA mapping** | Which tasks and work activities an occupation involves; importance and frequency category of each task | Free download | Ratings come with standard errors, confidence bounds and a "Recommend Suppress" low-precision flag ([Task Ratings dictionary](https://www.onetcenter.org/dictionary/30.1/excel/task_ratings.html)) | **Yes**. Gives no minutes |
| **OEWS / ASHE wages + ECEC load** | Price of an hour of a given occupation | Free download / API | Sampling error published per estimate (OEWS datatype 05 "wage percent relative standard error", [oe.datatype](https://download.bls.gov/pub/time.series/oe/oe.datatype)) | **Yes** |
| **Automation-exposure studies** | Which tasks or occupations current technology could technically change | Free papers and data | Subjective labels; see section 4.3 | Yes, for context only |
| **Process benchmarks** (APQC and others) | Cost per transaction, cycle time and FTEs for large organizations | Paid membership for current data; old medians published in articles | Quartiles from self-reported surveys (section 5.3) | **Partly** (dated medians) |
| **Reference-class ("outside view") forecasting** | Corrects a single estimate using outcomes of similar past cases | A set of comparable cases | Flyvbjerg, "From Nobel Prize to Project Management: Getting Risks Right", *Project Management Journal* 37(3), 2006 ([arXiv:1302.3642](https://arxiv.org/abs/1302.3642), via search summary) | Yes in principle. This is why benchmarks from similar firms beat a guess |

**Conclusion.** Every method that actually *measures* time needs access to the work: observation, the company's
logs or its desktops. From outside, the app can only (a) structure the estimate as TDABC, (b) get volumes from the
company's own words, (c) price the hour with official statistics, and (d) borrow unit times from named benchmarks
or ask for them.

---

## 4. Occupations, tasks, wages and automation potential

### 4.1 O*NET: map an operation to occupations and tasks

- **Coverage and licence.** O*NET 31.0 is the current database, released under CC BY 4.0
  ([O*NET database page](https://www.onetcenter.org/database.html)). It is US-only and uses O*NET-SOC codes.
- **Task Ratings** (file added in release 13.0) carries three scales per task: Importance (IM), Relevance (RT) and
  Frequency (FT, categories 1–7). Each rating comes with N, standard error, lower and upper CI bounds and a
  "Recommend Suppress" flag ([data dictionary 30.1](https://www.onetcenter.org/dictionary/30.1/excel/task_ratings.html)).
- **Frequency categories** run: 1 "Yearly or less", 2 "More than yearly", 3 "More than monthly", 4 "More than
  weekly", 5 "Daily", 6 "Several times daily", 7 "Hourly or more"
  ([Task Categories](https://www.onetcenter.org/dictionary/30.1/excel/task_categories.html)). These give the share
  of workers reporting each frequency, not minutes. They can support a statement like "a daily task for most
  bookkeepers" but not an hours figure.
- **Detailed Work Activities (DWAs)** are cross-occupation activities. Each is linked to the task statements, and
  so to the occupations, that require it ([Tasks to DWAs](https://www.onetcenter.org/dictionary/30.0/text/tasks_to_dwas.html)).
  Eloundou et al. count 2,087 DWAs in the version they used ([arXiv:2303.10130](https://arxiv.org/abs/2303.10130)).
  DWAs suit the app well: "Compile data or documentation" or "Reconcile records of sales or other financial
  transactions" describe an *operation*, independent of job title.
- **O*NET OnLine** shows task importance on a 0–100 display scale. For example, "Reconcile or note and report
  discrepancies found in records" is 82 for 43-3031.00 ([O*NET OnLine](https://www.onetonline.org/link/details/43-3031.00)).
  Work-context items give frequencies such as "E-Mail: 94% every day" for that occupation (same page).
- **O*NET Web Services** offers an API with the same occupation keyword search used on O*NET OnLine, under CC BY 4.0,
  after registration ([O*NET Web Services](https://services.onetcenter.org/)). Use it to map a job-post title to an
  O*NET-SOC code.
- Freight example: Cargo and Freight Agents (43-5011.00) includes "Estimate freight or postal rates and record
  shipment costs and weights" and "Determine method of shipment and prepare bills of lading, invoices, and other
  shipping documents" ([O*NET OnLine 43-5011.00](https://www.onetonline.org/link/summary/43-5011.00)). No O*NET task
  says "quote".

### 4.2 Wages per occupation

**US: BLS OEWS.**

- Annual estimates with a May reference date. May 2025 is the latest. Each is built from about 1.1 million
  establishments sampled over 3 years. Covers wage and salary workers in nonfarm establishments and excludes the
  self-employed and owners of unincorporated firms ([OEWS overview](https://www.bls.gov/oes/oes_emp.htm)).
- Published for the nation, states and metro areas, and by industry.
- Free through the [BLS public API](https://api.bls.gov/publicAPI/v2/timeseries/data/). Series IDs combine area,
  industry, SOC code and datatype; datatypes are listed in
  [oe.datatype](https://download.bls.gov/pub/time.series/oe/oe.datatype) (06–10 = hourly 10th/25th/median/75th/90th
  percentile).
- Use the **median**, not the mean, and the industry-specific series where it exists.

**UK: ONS ASHE.**

- Annual Survey of Hours and Earnings, based on "a 1% sample of employees, using HM Revenue and Customs Pay As You
  Earn (PAYE) records". Occupations follow SOC 2020. Median full-time hourly earnings excluding overtime were
  £20.81 in April 2026 (provisional)
  ([ASHE 2026 bulletin](https://www.ons.gov.uk/employmentandlabourmarket/peopleinwork/earningsandworkinghours/bulletins/annualsurveyofhoursandearnings/2026)).
- Occupation-level tables by 4-digit SOC are published as an annual dataset under the Open Government Licence v3.0.
  The 2026 provisional edition was released 22 October 2026
  ([ASHE occupation dataset](https://www.ons.gov.uk/employmentandlabourmarket/peopleinwork/earningsandworkinghours/datasets/occupation4digitsoc2010ashetable14)).
  The page URL still says "SOC 2010". Check which SOC version each edition uses before mapping codes.
- **Gap:** no single official UK equivalent of ECEC's benefits ratio was located for this note.

**India: MoSPI PLFS.**

- The Periodic Labour Force Survey publishes average wage/salary earnings of regular wage/salaried employees by
  **1-digit NCO-2015 occupation division** only ([MoSPI table page](https://mospi.gov.in/node/29542), via search
  summary; not opened).
- This is far coarser than OEWS (for example, "Clerical support workers" as a single group). Use it only with an
  explicit "broad occupational group" caveat.

**UAE.**

- No official wage-by-occupation table was found. Reports say the FCSC publishes Labour Force Survey results
  (ISCO-08 occupations) as Excel files ([Gulf Labour Markets and Migration programme](https://gulfmigration.grc.net/?p=11364),
  via search summary). A Dubai Statistics Center LFS table gives wage *bands*, not averages, from 2017 (same
  source).
- Salary guides from recruiters (e.g. Michael Page) are private, not official statistics.
- **Treat UAE labour cost as unknown.** Give hours only.

**Cross-country fallback: ILOSTAT.** ILOSTAT publishes an annual series "Average monthly earnings of employees by
sex and occupation" from its COND database. Because ILO applies international standards, it may differ from
national figures ([ILOSTAT wages topic](https://ilostat.ilo.org/topics/wages/), via search summary). Coverage and
occupation detail (usually ISCO major groups) vary by country.

### 4.3 Fully loaded labour cost

**BLS ECEC, June 2026** (released 9 September 2026):

- Private industry: $46.89/h total compensation, of which wages $32.82 (70.0%) and benefits $14.07 (30.0%)
  ([ECEC release](https://www.bls.gov/news.release/ecec.nr0.htm)).
- By establishment size ([Table 6](https://www.bls.gov/news.release/ecec.t06.htm)):

| Establishment size | Total comp. $/h | Wages $/h (%) | Benefits $/h (%) | Total ÷ wages |
|---|---|---|---|---|
| 1–49 workers | 37.64 | 27.88 (74.1) | 9.76 (25.9) | 1.35 |
| 50–99 | 41.03 | 29.84 (72.7) | 11.19 (27.3) | 1.38 |
| 100–499 | 47.96 | 33.41 (69.7) | 14.55 (30.3) | 1.44 |
| 500+ | 67.68 | 43.81 (64.7) | 23.87 (35.3) | 1.54 |

- By occupation group ([Table 4](https://www.bls.gov/news.release/ecec.t04.htm)): office and administrative support
  $36.73 total / $25.22 wages (68.7%); professional and related $73.69 / $50.98 (69.2%).

**Caveat on mixing ECEC with OEWS.** ECEC counts paid leave as a benefit, while OEWS hourly wages are annual pay
spread over 2,080 paid hours. Multiplying an OEWS wage by an ECEC ratio therefore slightly double-counts paid
leave. US agencies do combine the two anyway (see the HHS report below), so the app should state the method rather
than "correct" it.

**Overhead multipliers and their sources:**

- **HHS default ×2.** Benefits plus indirect costs are assumed equal to 100% of pre-tax wages "when industry- or
  program-specific data are not readily available"
  ([HHS Standard Values 2025](https://aspe.hhs.gov/sites/default/files/documents/639756a60fbe7e51786bcec176ad52f1/Standard-RIA-Values-2025.pdf)).
  The background report gives the formula: fully loaded = wage × (1 + benefit rate) × (1 + indirect rate)
  ([HHS/ASPE, *Valuing Time in HHS Regulatory Impact Analyses*, June 2017](https://aspe.hhs.gov/sites/default/files/private/pdf/257746/VOT.pdf)).
- The same report lists implied multipliers: 1.8 for federal staff (OMB 12% overhead), 1.9 in government
  consulting, and 1.67–4.36 in DOL private-sector guidance. It also notes that "there are no publicly available
  resources that provide company-specific indirect rates by industry sector."
- Grant Thornton's government-contractor surveys (as cited in that report) put the median labour overhead at 36%
  (2015). The 2001 survey found the smallest firms had the highest mean overhead rate.

**For the app:**

- Low and likely: ECEC size-class ratio (benefits only).
- High: ×2 (benefits plus overhead).
- Never go above ×2 without a company-specific source.

### 4.4 Task-level automation potential: context, not a multiplier

All of these estimate *technical* potential. None measures time saved at a specific firm.

**McKinsey Global Institute, *A Future That Works* (January 2017).**

- About half of the activities people are paid to do could be automated by adapting currently demonstrated
  technologies. Fewer than 5% of occupations could be fully automated, and about 60% have at least 30% of
  activities that could be. Based on more than 2,000 work activities across about 800 occupations, assessed against
  18 capabilities ([MGI report page](https://www.mckinsey.com/mgi/our-research/harnessing-automation-for-a-future-that-works),
  via search summary; the site timed out when fetched).
- A companion *McKinsey Quarterly* piece gives "as many as 45 percent"
  ([Four fundamentals of workplace automation](https://www.mckinsey.com/featured-insights/future-of-work/four-fundamentals-of-workplace-automation),
  via search summary).

**MGI, *The economic potential of generative AI* (2023).** Generative AI and other technologies could automate
activities absorbing 60–70% of employees' time. Half of today's work activities could be automated between 2030
and 2060, midpoint 2045, in its adoption scenarios
([MGI](https://www.mckinsey.com/capabilities/mckinsey-digital/our-insights/the-economic-potential-of-generative-ai-the-next-productivity-frontier),
via search summary).

**MGI, *Agents, robots, and us* (November 2025).** Currently demonstrated technology could in theory automate
activities accounting for about 57% of US work hours. The authors frame this as technical potential, not a job-loss
forecast ([MGI](https://www.mckinsey.com/mgi/our-research/agents-robots-and-us-skill-partnerships-in-the-age-of-ai),
via search summary).

**Frey & Osborne.**

- Working paper dated 17 September 2013 ([PDF](https://www.oxfordmartin.ox.ac.uk/downloads/academic/The_Future_of_Employment.pdf));
  journal version *Technological Forecasting and Social Change* 114:254–280, 2017
  ([doi:10.1016/j.techfore.2016.08.019](https://doi.org/10.1016/j.techfore.2016.08.019)).
- Estimates a probability of computerisation for 702 occupations using a Gaussian process classifier trained on 70
  hand-labelled occupations and O*NET "bottleneck" variables. About 47% of US employment falls in the high-risk
  category.
- They "make no attempt to estimate the number of jobs that will actually be automated", over "some unspecified
  number of years, perhaps a decade or two."
- This is **occupation-level**: Accountants and Auditors get 0.94 and Bookkeeping clerks 0.98 (appendix of the same
  PDF). It cannot say which *tasks* or what share of *time*.

**Critique: Arntz, Gregory & Zierahn (OECD 2016).** Their task-based re-estimate, which allows for differing tasks
within occupations, finds on average 9% of jobs automatable across 21 OECD countries (6% Korea to 12% Austria)
([OECD SEM Working Paper 189, doi:10.1787/5jlz9h56dvq7-en](https://doi.org/10.1787/5jlz9h56dvq7-en), via search
summary). Use it as the reason **not** to quote Frey & Osborne to a prospect.

**Eloundou, Manning, Mishkin & Rock, "GPTs are GPTs" (arXiv 2303.10130, v5 August 2023).**

- *Exposure* means an LLM could cut the time to complete a DWA or task by at least 50% at equivalent quality. Labels
  are E0 (none), E1 (direct) and E2 (with software built on LLMs) ([arXiv PDF](https://arxiv.org/abs/2303.10130)).
- Headline results: about 80% of US workers could have at least 10% of tasks affected, and about 19% at least 50%.
  The authors "do not make predictions about the development or adoption timeline."
- Limitations they list include the "subjectivity of the labeling".
- Task-level labels are public under MIT licence ([openai/GPTs-are-GPTs](https://github.com/openai/GPTs-are-GPTs),
  `data/full_labelset.tsv`). Human and GPT-4 labels often disagree. For 13-2011.00, "Review accounts for
  discrepancies and reconcile differences" is human E0 but GPT-4 E2. For 43-3031.00, "Check figures, postings, and
  documents for correct entry…" is human E0 but GPT-4 E1 (read from that file).

**Rule for the app.** Exposure labels may be used to say "this is the kind of task current tools can speed up" and to
*pick* which operation to discuss. They must not be multiplied into the hours estimate ("60% of your 300 hours"),
because:

- none of these studies weights tasks by time at a specific firm;
- all of them measure technical potential, not realised savings;
- the labels are subjective and disagree with each other.

---

## 5. Data sources

### 5.1 Table

| Source | URL | What it gives | Coverage | Licence / cost | How checked |
|---|---|---|---|---|---|
| Kaplan & Anderson TDABC | [HBR 2004](https://hbr.org/2004/11/time-driven-activity-based-costing); [HBS excerpt](https://www.library.hbs.edu/working-knowledge/rethinking-activity-based-costing) | Method; 80–85% practical capacity; 5–10% target | General | HBR paywalled; excerpt free | Excerpt read |
| O*NET database 31.0 | https://www.onetcenter.org/database.html | Tasks, DWAs, importance/frequency ratings | US occupations | CC BY 4.0, free | Read |
| O*NET Web Services | https://services.onetcenter.org/ | API, keyword → occupation | US | CC BY 4.0, registration | Read |
| BLS OEWS | https://www.bls.gov/oes/ ; API https://api.bls.gov/publicAPI/v2/timeseries/data/ | Wage percentiles by occupation × industry × area | US, May 2025 | Public domain, free | API queried |
| BLS ECEC | https://www.bls.gov/news.release/ecec.nr0.htm | Wages vs benefits per hour, by size, occupation group | US, June 2026 | Free | Read |
| HHS/ASPE standard values; Valuing Time report | [2025 PDF](https://aspe.hhs.gov/sites/default/files/documents/639756a60fbe7e51786bcec176ad52f1/Standard-RIA-Values-2025.pdf); [2017 PDF](https://aspe.hhs.gov/sites/default/files/private/pdf/257746/VOT.pdf) | ×2 default load; survey of multipliers | US | Free | Read |
| ONS ASHE | [dataset](https://www.ons.gov.uk/employmentandlabourmarket/peopleinwork/earningsandworkinghours/datasets/occupation4digitsoc2010ashetable14) | Hourly pay by 4-digit SOC | UK, April 2026 provisional | OGL v3.0, free | Read |
| MoSPI PLFS | https://mospi.gov.in/node/29542 | Earnings by 1-digit NCO division | India | Free | Search summary only |
| ILOSTAT COND | https://ilostat.ilo.org/topics/wages/ | Monthly earnings by occupation, many countries | Varies | Free | Search summary only |
| UAE FCSC / DSC | (no wage-by-occupation table found) | LFS by ISCO-08; wage bands (Dubai 2017) | UAE | — | Search summary only |
| APQC Open Standards Benchmarking | https://www.apqc.org/what-we-do/benchmarking/open-standards-benchmarking | Cost per transaction, cycle times, FTEs per $1B revenue | Mostly large organizations | Members; non-members $5,000 per assessment (2022 FAQ) | Blocked (HTTP 403); search summary |
| APQC medians on CFO.com | [AP cost](https://www.cfo.com/news/metric-of-the-month-accounts-payable-cost/659393/); [monthly close](https://www.cfo.com/news/metric-of-the-month-cycle-time-for-monthly-close/659297/) | Published quartiles, 2018 | Cross-industry | Free | Read |
| GPTs-are-GPTs labels | https://github.com/openai/GPTs-are-GPTs | Task-level exposure labels | O*NET tasks | MIT | Downloaded |
| Frey & Osborne | [PDF](https://www.oxfordmartin.ox.ac.uk/downloads/academic/The_Future_of_Employment.pdf) | Occupation probabilities | 702 US occupations | Free | Read |
| MGI reports | links in 4.4 | Activity-level technical potential | Global / US | Free | Search summary only |

### 5.2 Countries without usable wage data

If the country has no occupation-level official wage (UAE today), the app gives **hours only**. It may add "labour
cost depends on your team's pay". It must not convert a US or UK wage into local currency as if it were local data.

### 5.3 Public process benchmarks (labelled by publisher)

**APQC (first-party benchmarking body).** APQC's own CFO for the CFO.com columns:

- Total cost to process accounts payable: top quartile $2.07 per invoice or less, median $5.83, bottom quartile $10
  or more. 1,485 organizations. Published 5 February 2018
  ([Wiggins, CFO.com](https://www.cfo.com/news/metric-of-the-month-accounts-payable-cost/659393/)). The industry
  median for distribution/transportation is $1.14 (same).
- Cycle time from running the trial balance to completing consolidated statements: top quartile 4.8 days or less,
  median 6.4, bottom quartile 10 or more. 2,300 organizations, General Accounting Open Standards Benchmarking
  survey. Published 5 March 2018
  ([Wiggins, CFO.com](https://www.cfo.com/news/metric-of-the-month-cycle-time-for-monthly-close/659297/)).
- An APQC research fellow reported labour as "typically 62% of total AP costs" (2015)
  ([Driscoll, CFO.com](https://www.cfo.com/news/metric-of-the-month-accounts-payable-process-cost/663738/)).

Caveats: these figures are 8+ years old and drawn largely from big organizations. APQC's headline staffing measure
is FTEs per $1 billion revenue, which does not scale down to a 10-person firm. **Current** APQC data, including
Benchmarks on Demand, requires membership or a fee (APQC OSB FAQ, 2022, via search summary).

**Accounting-firm surveys (vendor-sponsored, so lower reliability):**

- Canopy with CPA Practice Advisor, 2024: average 9.3 h/week on client communication, target 7.2
  ([CPA Practice Advisor](https://www.cpapracticeadvisor.com/2024/09/11/survey-results-are-in-charting-the-future-of-accounting/110324/),
  via search summary; sample size not confirmed).
- HubSync, "State of Client Experience in Accounting", November 2026: half of respondents named chasing documents
  as the process consuming most staff time. Sample size is not given in the article
  ([CPA Practice Advisor](https://www.cpapracticeadvisor.com/2026/11/11/report-shows-operational-challenges-facing-cpa-firms/193690/)).

Use these to choose *which* operation to raise, not as unit times.

**Benchmark rules for the app:**

1. Name the publisher, year and population.
2. Never present a large-company benchmark as applying to a small firm.
3. Treat vendor surveys as "reported by firms surveyed by [vendor]".

---

## 6. Signals from public data for a specific company

| Signal | Where | What it can give | Reliability notes |
|---|---|---|---|
| Stated client or customer counts ("400+ clients", "1,200 shipments a month") | Company site, case studies, award entries | **Volume** (best input) | Marketing numbers are often rounded up. Store the exact quote and URL; use as the high end if worded "over" or "+" |
| Job posts | Indeed (the app already sources via Apify) | Role → O*NET code; volume phrases ("process 300 invoices a month", "manage 80 client accounts"); tools named (Excel, QuickBooks) | A volume stated by the employer about the job is the strongest outside evidence for a unit count. Keep the quote verbatim |
| Headcount | Team page; LinkedIn company page size band | Staff numbers for method 2.2 and for ECEC size class | LinkedIn size is a band the page admin chooses; "employees on LinkedIn" counts only members who list the firm. Both drift (third-party explanations only, via search summary; no official LinkedIn help page found). Per project memory, LinkedIn data is reachable only through search results |
| Service lines | Site navigation, services pages | Which operations exist (tax returns, payroll, bookkeeping, customs brokerage) | Presence only, not volume |
| Industry and size | Registry archetype, Maps category | Which O*NET occupations and ECEC size row to use | Industry context, never company fact (project invariant) |
| Seasonality | Industry knowledge, job-post timing | When the hours fall (tax season, year-end) | Spread over the season only when stated; otherwise report annual hours |

---

## 7. Confidence: ranges, and when to say "we don't know"

**Ranges.**

- Compute low / likely / high by multiplying the lows, the likely values and the highs.
- This "interval of products" is wider than a statistical interval, on purpose. It is deterministic and easy to
  audit (the project requires deterministic scoring and state).
- Report the **ratio high ÷ low** and the **driver**: the input whose own high ÷ low is largest.
- Round to 2 significant figures (for example "about 150–600 hours a year"). Never quote to the dollar.

**Confidence grade**, stored with every estimate:

| Grade | Volume | Unit time | Wage | May be stated to the prospect as |
|---|---|---|---|---|
| A | Company-stated | Company-stated | OEWS/ASHE for mapped occupation | "Based on what you've published…" |
| B | Company-stated | Named first-party benchmark | Official | "Based on [publisher] figures for…" |
| C | Headcount or industry typical | Assumption range | Official | A question only, with the arithmetic shown ("if each takes 30–120 minutes…") |
| D | Unknown | — | — | Nothing numeric |

**The app must say it does not know (no number) when any of these hold:**

1. There is no volume signal and no headcount.
2. The operation maps to no O*NET task or DWA with reasonable confidence, or plausibly to occupations whose median
   wages differ by more than ~2× and nothing says who does the work. (The ~2× threshold is a design choice, not a
   sourced figure.)
3. The country has no official occupation wage (UAE): hours only.
4. The high ÷ low ratio exceeds a fixed threshold (suggested: 10×, a design choice to be approved). The estimate is
   then a guess dressed as a number.
5. The only unit-time source is a vendor's marketing claim.
6. Any input would have to be made up to complete the formula.

**Logging.** Every input is stored with `value`, `unit`, `source_url`, `quote`, `retrieved_at` and `kind`
(`company_stated` | `official_statistic` | `first_party_benchmark` | `vendor_survey` | `assumption`). Anything of
kind `assumption` can only appear in a question, never in a claim.

---

## 8. Honest phrasing for outreach

**Example sentences.** Placeholders in brackets are filled only from logged inputs.

1. *(Grade A/B)* "You mention looking after around 300 clients. If collecting each client's documents takes
   somewhere between half an hour and two hours across reminders and checking, that's roughly 150–600 hours a
   season. How close is that for you?"
2. *(Cost, with basis)* "At the US median for bookkeeping clerks in accounting firms ($23.66 an hour, BLS, May
   2025) plus typical small-employer benefits, each 100 hours of that work costs about $3,200 in staff time. More
   if a qualified accountant does it."
3. *(Benchmark, labelled)* "APQC's cross-industry survey put the median month-end close at 6.4 days in 2018, with
   the top quarter at under 5. Those were mostly larger organizations, so I'd be curious where a firm your size
   lands."
4. *(Job-post signal)* "Your posting for an AP clerk says the role processes about 300 invoices a month. That
   volume is usually where matching and chasing approvals starts eating whole days. Is it most of the role, or a
   slice of it?"
5. *(Don't know)* "I can't size this from the outside. It depends on how many quotes you turn around a week and how
   long each takes. If you tell me those two numbers I'll show you the arithmetic."

**Never say:**

- **A specific saving as fact.** "This saves 10 hours a week", "cut costs by 40%".
- **An assumption as their reality.** "You spend X hours on…" when X is grade C.
- **Macro automation shares applied to the prospect.** "AI can automate 60–70% of your team's time" (MGI 2023),
  "47% of jobs" (Frey & Osborne), "80% of workers" (Eloundou). These are technical-potential figures for whole
  economies.
- **Uncited peer claims.** "Firms like yours typically…" without the publisher, year and population.
- **A US wage as local pay.** Converting a US or UK wage into AED or INR and presenting it as local pay.
- **False precision.** Dollar amounts to the unit, or ranges without their basis.
- **Unverified benchmarks.** Any figure marked "(via search summary)" in this note until someone has read it at
  the primary source.

---

## 9. Open questions and limits

- **No public unit times for SME back-office tasks.** This is the central gap. TDABC assumes interviews; work
  measurement assumes access. The only honest route from outside is to ask. The app could collect replies as
  first-party data (with consent) to build its own reference class over time. That needs a decision, because it
  creates a new data store.
- **Owner/partner time** has no OEWS wage, since the self-employed and owners are excluded. The accountant (or
  equivalent) median is a proxy and must be labelled.
- **ECEC + OEWS double-count paid leave** slightly (4.3). Accept and disclose, or adjust; this needs a decision.
- **The ×2 overhead upper bound** is a US federal regulatory default, not an SME measurement. HHS itself notes no
  public source of company-specific indirect rates.
- **APQC current data is paid.** The public medians date from 2018 and come mostly from large organizations.
  Buying a membership would be a paid integration and needs approval.
- **Country coverage.**
  - UK: ASHE is good, but no ECEC-equivalent load ratio was found.
  - India: PLFS earnings are only by 1-digit NCO division.
  - UAE: no official occupation wage table found.
- **Sources not opened at the primary location** (blocked, paywalled or timed out): McKinsey (all three reports),
  the APQC site, the Process Mining Manifesto, UiPath docs, OECD 2016, Tippett 1935, the Canopy survey, MoSPI and
  ILOSTAT pages, and Flyvbjerg 2006. Their figures here come from search summaries and must be re-checked before
  external use.
- **Not found in an accessible primary source:** MTM accuracy figures; stopwatch time-study accuracy (ILO
  *Introduction to Work Study* not read).
- **O*NET versions.** The GPTs-are-GPTs labels use the O*NET task IDs of 2023. Join on Task ID with care against
  O*NET 31.0.
- **Seasonality** (tax season, year-end) changes "hours per month" a lot. Report annual hours unless the company
  states the season.
