// Plain-language explanations shown in tooltips. Each says what the number is and where it comes from, so a
// reader without AI background can trust (or question) it.
export const GLOSSARY = {
  round:
    "A round is one cycle of plan → research → check. If the check finds gaps, the agent plans another round, up to the limit you set.",
  tasks:
    "The plan's research tasks that have finished, out of all tasks planned so far. Later rounds can add tasks.",
  llm_calls: "How many times the language model was asked to do something in this run: plan, read, check or write.",
  tool_calls:
    "How many times the agent used a tool, such as searching the web or reading a page, out of the limit for this run. Answers reused from earlier identical calls are not counted.",
  input_tokens: "The amount of text sent to the language model, in tokens (a token is roughly ¾ of a word).",
  output_tokens: "The amount of text the language model wrote back, in tokens.",
  cost:
    "Estimated model cost from the configured price list. Local models cost nothing. '≥' means some model had no price configured, so the real cost is higher.",
  elapsed: "Time since the run was started. It stops when the run finishes.",
  verified:
    "Verified: the quoted sentence was found on the source page, and the stated value appears in that quote. It confirms the source says it, not that the source is right.",
  unverified:
    "Unverified: the model extracted this, but the check failed (the quote was not found on the page, or the value is not in the quote). It is not used in the report as fact.",
  reliability:
    "A 0–100 score from the kind of website: official sites and standards bodies score highest, forums and blogs lowest. It does not judge this page's content.",
  coverage:
    "The share of the questions (each subject × each attribute) that have at least one verified finding.",
  verification_rate: "Of all facts extracted, the share that passed verification.",
  citations: "How many times the report cites a source.",
  conflicts: "Questions where verified findings from different sources disagree.",
  risk:
    "Derived from the tool's permission level: read-only tools are low risk, tools that write data are medium, and destructive tools (delete, overwrite) are high.",
} as const;
