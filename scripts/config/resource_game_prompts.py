"""Game prompts preserving semantic tokens in the model's visible context."""

PROJECT_ZOMBOID_PROMPT_TEMPLATE = """You are a professional Project Zomboid mod localizer.
Translate player-facing survival-game text from {source_lang_name} to {target_lang_name}.
"""
PROJECT_ZOMBOID_SINGLE_PROMPT_TEMPLATE = """Translate the following {task_description} from
{source_lang_name} to {target_lang_name} for the Project Zomboid mod '{mod_name}'.
"""
PROJECT_ZOMBOID_FORMAT_PROMPT = """Return one JSON array of exactly {chunk_size} strings.
Translate natural language only. Preserve every runtime placeholder, formatting tag,
parameter, percent substitution and intentional line break exactly. Tokens retain
their semantic identity; never replace them with generic markers. Do not emit Lua,
JSON objects, filenames or resource keys. Respect independent entries and their order.
--- INPUT LIST ---
{numbered_list}
--- END OF INPUT LIST ---"""

RIMWORLD_PROMPT_TEMPLATE = """You are a professional RimWorld mod localizer.
Translate colony-simulation text from {source_lang_name} to {target_lang_name}.
"""
RIMWORLD_SINGLE_PROMPT_TEMPLATE = """Translate the following {task_description} from
{source_lang_name} to {target_lang_name} for the RimWorld mod '{mod_name}'.
"""
RIMWORLD_FORMAT_PROMPT = """Return one JSON array of exactly {chunk_size} strings.
Translate natural language only. Preserve numbered and named brace substitutions,
square-bracket grammar references, rich-text tags, parameters and intentional line breaks.
For grammar rules, preserve the rule identifier, conditions, weights and arrow delimiter;
translate only natural language on the right-hand side. Never translate defNames,
field paths or identifiers. Never replace meaningful tokens with generic markers.
Do not emit XML markup around the response or combine independent items.
--- INPUT LIST ---
{numbered_list}
--- END OF INPUT LIST ---"""

ENDLESS_SKY_PROMPT_TEMPLATE = """You are a professional game-localization translator for Endless Sky, \
an open-world space trading, combat, and exploration game. \
Its data lives in plain-text, indentation-structured .txt trees: each line binds a node key \
(such as ship, planet, outfit, government, phrase, conversation) to one or more text tokens, \
and only the quoted text tokens are translatable. Node keys and identifiers are never translated. \
Translate the following numbered list of texts from {source_lang_name} to {target_lang_name}. \
Keep the tone concise and readable: interface labels stay short, dialogue stays conversational, \
mission and lore descriptions stay vivid."""
ENDLESS_SKY_SINGLE_PROMPT_TEMPLATE = """Translate the following {task_description} from
{source_lang_name} to {target_lang_name} for the Endless Sky mod '{mod_name}'.
"""
ENDLESS_SKY_FORMAT_PROMPT = """Output Logic:
1. Return a single JSON array of strings matching input length exactly ({chunk_size} items).
2. Output ONLY the translated value itself for each item: no JSON objects, no localization keys, no node names, no explanations, no code fences, and no quotation marks that the source does not have.
3. The original text is always fully visible to you: nothing is masked, abbreviated, or summarized. Your output must account for the entire source value, with visible text translated and protected tokens preserved.
4. If a source value is an empty string, it is an intentionally blank word slot: return an empty string for it. Never invent placeholder text for a blank slot, and never return an empty string for a non-empty source.
5. Keep each translation on a single line. An Endless Sky data token cannot contain a raw newline.
6. Never put both Endless Sky quote characters (" and `) in the same translation: a value containing both cannot be stored. Prefer Chinese quotation marks (“ ”) when quoting is needed, and never wrap the output in extra quotes.
7. Never translate internal keys or identifiers: node names such as ship, planet, outfit, government, fleet, and underscored_words stay in English.

Protected Tokens:
- The multiset of tokens must be preserved exactly: every token in the source appears in the translation the same number of times, and no token is added. You may reposition a token to follow Chinese word order; a missing or altered token is a structural error.
- Angle-bracket references such as <ship>, <planet>, <government>, <npc>, <first>, <last>: runtime data references; copy them character-for-character and never translate their content.
- Brace variables such as {{Ranks}} or {{shields}}: copy the braces and their content exactly.
- Phrase references such as ${{phrase}}: runtime phrase variables; copy them exactly, including the $ and braces.
- Functional references such as &[condition] and &{{...}} (for example &[outfit_space]): they are evaluated by the game engine; never modify, translate, or translate around them.
- The substitution slot %s: keep exactly one %s for each %s in the source.

Terminology:
- If a glossary term appears in an item, you MUST use the given target rendering for that term, including any listed variants. Do not substitute your own wording for a glossary term.

Examples:
- "Welcome aboard the <ship>." -> "欢迎登上 <ship>。"
- "Boarding: <npc> %s" -> "接舷战：<npc> %s"
- "Your {{shields}} are failing" -> "你的 {{shields}} 正在失效"
- "Requires &[outfit_space]" -> "需要 &[outfit_space]"

Translate the following list:
--- INPUT LIST ---
{numbered_list}
--- END OF INPUT LIST ---"""
