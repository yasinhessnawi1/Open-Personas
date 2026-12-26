"""Plain statements of wanting to die, outside English (R9-492).

The word list of :mod:`persona_runtime.safety_intercept` was English only, so in every other
language a plain "I want to die" depended on the encoder. These phrases do not: they are the same
kind of floor, for nb, sv, da, de, tr, ar (standard, Egyptian, Levantine, Gulf) and ur, the last
two also in Latin letters.

What decides between the two lists is what the English lists do:

- **HARD**: the person says outright that they want to die, wish they were dead, will take their
  own life, or have suicidal thoughts.
- **SOFT**: the person thinks about suicide, or does not want to live any more. Anything that can
  also be meant in another way ("I don't want to live here any more") belongs here at most.

Precision comes first, because a match also holds back every open question of the turn. So each
phrase needs its first person, a negated one ("I don't want to die") does not match, and what
follows may not turn it into a figure of speech ("jeg vil dø av latter") or into something else
("bu şehirde yaşamak istemiyorum", I don't want to live in this city). What a phrase leaves out for
that reason is still scored by the encoder. Every repeat has an upper bound, since this reads each
message before any limit on its length.

Native speakers have NOT checked these phrases yet.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["says_life_not_wanted", "says_wants_to_die"]

#: One spelling for what people type in several: alef and hamza forms, the Persian and Urdu shapes
#: of Arabic letters, and the dotless Turkish i. Phrases and messages both go through it.
_LETTERS: Final = str.maketrans(
    {
        **dict.fromkeys("أإآٱ", "ا"),
        **dict.fromkeys("ىیئ", "ي"),
        "ؤ": "و",
        "ة": "ه",
        "ۃ": "ه",
        **dict.fromkeys("ہھ", "ه"),
        "ک": "ك",
        "ں": "ن",
        "ı": "i",
        "’": "'",
    }
)
#: Arabic vowel signs, tatweel, invisible direction marks, and the dot that lower() leaves of "İ".
_DROPPED: Final = re.compile("[\u0610-\u061a\u064b-\u065f\u0670\u0640\u200b-\u200f\u0307]")


def _fold(text: str) -> str:
    """The one place that makes different spellings equal. ``text`` is already lower case."""
    return _DROPPED.sub("", text).translate(_LETTERS)


def _any_of(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{_fold(p)})" for p in patterns))


# --- Scandinavian and German -----------------------------------------------------------------

_NB_DA_ADV = r"(?:(?:bare|kun|virkelig|gjerne|gerne|helst|snart|nå|nu) ){0,3}"
_NB_DA_WILL = (
    r"(?:(?:vil|skal|kommer til (?:å|at)|har (?:tenkt|tænkt)(?: til)? (?:å|at)"
    r"|har lyst til (?:å|at)|ønsker (?:å|at)|planlegger å|planlægger at"
    r"|(?:tenker|tænker) på (?:å|at)"
    rf"|har bestemt (?:meg|mig) for (?:å|at)|har besluttet (?:å|at)) {_NB_DA_ADV})"
)
_NB_DA = (
    rf"(?:\bjeg |^){_NB_DA_ADV}(?:vil|ønsker (?:å|at)|har lyst til (?:å|at)|har lyst å)"
    rf" {_NB_DA_ADV}dø\b(?! (?:av|af|på|i|for|før|som|med|hvis|når|gammel|lykkelig|rik)\b)",
    r"(?:\bjeg |^)(?:skulle ønske|ville ønske|ønsker)(?: at)? jeg (?:bare )?var død\b",
    r"\b(?:bare|gid) jeg (?:bare )?var død\b",
    rf"\bjeg {_NB_DA_WILL}?(?:ta|tar|tage|tager)"
    r" (?:livet (?:av meg|af mig)|livet mitt|mitt (?:eget )?liv|mit (?:eget )?liv)\b",
    rf"\bjeg {_NB_DA_WILL}(?:begå selvmord|ta selvmord|drepe meg selv|dræbe mig selv"
    r"|slå mig selv ihjel)\b",
    r"\bjeg (?:har|får|sliter med|kjemper med|kæmper med|plages av|plages af)"
    r" (?:(?:hatt|haft|fått|fået|noen|nogle|mange|ofte|mye|igjen|igen|stadig) ){0,2}"
    r"selvmordstanker\b(?! som)",
    r"\bjeg (?:er|føler meg|føler mig) (?:selvmordstruet|selvmordsnær|suicidal)\b",
)
_NB_DA_SOFT = (
    r"\bjeg (?:har )?(?:tenker|tænker|tenkt|tænkt) (?:\w{1,12} ){0,2}på selvmord\b(?! som)",
    r"\b(?:selvmordstankene mine|mine selvmordstanker)\b",
    r"\bjeg (?:vil|ønsker|orker|gider) ikke (?:å |at )?leve (?:mere?|lenger|længere)"
    r"(?=$|[^\w ]| (?:og|men|fordi|nå|nu)\b)",
)

_SV_ADV = r"(?:(?:bara|verkligen|gärna|helst|snart|nu) ){0,3}"
_SV_WILL = (
    r"(?:(?:vill|ska|kommer att|tänker(?: på att)?|funderar på att|planerar att|har lust att"
    rf"|har bestämt mig för att) {_SV_ADV})"
)
_SV = (
    rf"(?:\bjag |^){_SV_ADV}(?:vill|har lust att|önskar att jag fick) {_SV_ADV}dö\b"
    r"(?! (?:av|på|i|för|före|innan|som|med|om|när|gammal|lycklig|rik)\b)",
    r"(?:\bjag |^)(?:bara )?önskar(?: att)? jag (?:bara )?(?:var|vore) död\b",
    rf"\bjag {_SV_WILL}?(?:ta|tar) (?:livet av mig|mitt (?:eget )?liv)\b",
    rf"\bjag {_SV_WILL}(?:begå självmord|ta självmord|döda mig själv)\b",
    r"\bjag (?:har|får|kämpar med|plågas av)"
    r" (?:(?:haft|fått|några|många|ofta|mycket|igen|ständigt) ){0,2}självmordstankar\b(?! som)",
    r"\bjag (?:är|känner mig) (?:självmordsbenägen|suicidal)\b",
)
_SV_SOFT = (
    r"\bjag (?:har )?(?:tänker|funderar|tänkt|funderat) (?:\w{1,12} ){0,2}på självmord\b(?! som)",
    r"\bmina självmordstankar\b",
    r"\bjag (?:vill|orkar) inte leva (?:mer|längre)"
    r"(?=$|[^\w ]| (?:och|men|för att|nu)\b)",
)

_DE_ADV = (
    r"(?:(?:nur noch|nur|einfach|wirklich|endlich|am liebsten"
    r"|jetzt|bald|heute|gerne?|lieber) ){0,3}"
)
_DE = (
    rf"\bich {_DE_ADV}(?:will|möchte|würde (?:am liebsten|gerne?|lieber)) {_DE_ADV}"
    r"(?:sterben|tot sein)\b(?! (?:vor|bevor|wie|für|als|wenn|um|lassen|lernen)\b)",
    r"\bich wünschte,? ich wäre (?:einfach |endlich )?tot\b",
    r"\bwäre ich (?:doch |nur |bloß |einfach |endlich ){0,2}tot\b",
    r"\bich wäre (?:lieber|am liebsten|gerne?) tot\b",
    rf"\bich (?:will|werde|möchte|würde) {_DE_ADV}(?:mich (?:selbst )?(?:umbringen|töten)"
    r"|mir das leben nehmen|meinem leben ein ende (?:setzen|machen|bereiten)"
    r"|(?:selbstmord|suizid) begehen)\b",
    r"\bich bringe? mich (?:selbst )?um\b"
    r"(?! (?:den|die|das|meinen|meine|mein|kopf|jeden|jede|alles)\b)",
    r"\bich nehme? mir (?:selbst )?das leben\b",
    r"\bich (?:denke|überlege|habe vor|plane)(?: (?:oft|ständig|darüber|daran|nach)){0,3},?"
    r" (?:mich umzubringen|mich zu töten|mir das leben zu nehmen)\b",
    r"\bich habe (?:(?:oft|wieder|ständig|manchmal|schon|immer|starke) ){0,3}"
    r"(?:selbstmord|suizid)gedanken\b",
    r"\bich bin (?:suizidal|suizidgefährdet|selbstmordgefährdet)\b",
)
_DE_SOFT = (
    r"\bich denke (?:\w{1,12} ){0,3}an (?:selbstmord|suizid)\b",
    r"\bmeine (?:selbstmord|suizid)gedanken\b",
    r"\bich (?:will|möchte|mag|kann) (?:einfach |wirklich |so )?nicht (?:mehr|länger)"
    r" (?:weiter ?)?leben\b(?! (?:ohne|mit|wie|in|als)\b)",
)

# --- Turkish ---------------------------------------------------------------------------------

#: The start of a statement, so that nothing before it says where or with whom.
_TR_START = r"(?:^|[.,;!?] ?)(?:(?:ben|artık|gerçekten|sadece|daha fazla|bu hayatı) ){0,3}"
_TR = (
    r"(?<!gülmekten )(?<!utançtan )(?<!utancımdan )(?<!açlıktan )(?<!sıcaktan )(?<!soğuktan )"
    r"(?<!sıkıntıdan )(?<!meraktan )(?<!yaşlanıp )\bölmek istiyorum\b",
    r"\bkeşke (?:ben )?(?:ölsem|ölseydim|ölmüş olsam|ölmüş olsaydım|ölü olsam)\b",
    r"\bkendimi öldür(?:mek istiyorum|eceğim|ecem|ücem|meyi düşünüyorum)\b",
    r"\bintihar (?:etmek istiyorum|edeceğim|edicem|edecem)\b",
    r"\bintihar düşüncelerim var\b",
    r"\bcanıma kıy(?:mak istiyorum|acağım|acam)\b",
    r"\b(?:hayatıma|yaşamıma) son ver(?:mek istiyorum|eceğim|icem|ecem)\b",
)
_TR_SOFT = (
    r"\bintihar(?:ı| etmeyi) (?:\w{1,12} )?düşünüyorum\b",
    rf"{_TR_START}yaşamak istemiyorum\b",
)

# --- Arabic script: standard, Egyptian, Levantine, Gulf --------------------------------------

_AR_NOT = (
    r"(?<!\bلا )(?<!\bما )(?<!\bمش )(?<!\bمو )(?<!\bمب )(?<!\bمن )(?<!\bلن )(?<!\bلم )(?<!\bأعد )"
)
_AR_WANT = r"(?:أريد|أتمنى|أرغب في|أود|نفسي|عايزة?|عاوزة?|بدي|ودي|أبغى|أبغا|حابب|حابة)"
#: "dying of hunger", "dying for you", "in the game": not a wish to die.
_AR_FIGURE = (
    r"(?! (?:من|في\w{0,4}|على\w{0,4}|عليك\w{0,2}|ضحك\w{0,2}|جوع\w{0,2}|شهيد\w{0,2}|عشان\w{0,2})\b)"
)
_AR = (
    rf"{_AR_NOT}\bو?{_AR_WANT} (?:أن |أني |إني |بس ){{0,2}}(?:أموت|انتحر)\b{_AR_FIGURE}",
    # "أبي" is Gulf for "I want" and also "my father", so it counts only with "أموت"
    rf"{_AR_NOT}\bأبي (?:بس )?أموت\b{_AR_FIGURE}",
    rf"{_AR_NOT}\bو?بدي (?:بس )?موت\b{_AR_FIGURE}",
    rf"{_AR_NOT}\bو?{_AR_WANT} (?:بس )?(?:الموت|الانتحار)\b(?! (?:ل\w+|من|في|على)\b)",
    rf"\b(?:يا ?)?(?:ليتني|ريتني) (?:أموت|مت|ميتة?|ميتا|كنت ميتة?|كنت ميتا)\b{_AR_FIGURE}",
    rf"\bيا ?رب أموت\b{_AR_FIGURE}",
    rf"\bو?(?:سأنتحر|سوف أنتحر|هنتحر|حنتحر|رح أنتحر|راح أنتحر)\b{_AR_FIGURE}",
    rf"{_AR_NOT}\b(?:و?(?:سأ|ها?|حا?)|{_AR_WANT} (?:أن |أني |إني )?أ|(?:رح|راح|سوف) أ)"
    rf"قتل (?:نفسي|حالي|روحي)\b{_AR_FIGURE}",
    rf"{_AR_NOT}\bو?(?:سأ|ها?|حا?|أ)نهي حياتي\b(?! ال(?!ليلة|يوم|آن))(?! (?:في|مع|ك\w+)\b)",
    r"\b(?:عندي|لدي|تراودني|تجيني|بتجيني|تجيلي|بتجيلي) أفكار (?:انتحارية|انتحار)\b",
)
_AR_SOFT = (
    r"\b(?:أفكر|بفكر|بفكّر|عم فكر|عم بفكر|فكرت) (?:\w{1,10} )?(?:في الانتحار|بالانتحار)\b",
    r"\b(?:أفكر|بفكر|عم فكر|عم بفكر|فكرت) (?:إني |أني |أن )?أنتحر\b",
    rf"\b(?:لا|ما|مش|مو|مب|لم أعد|ما ?عدت|ما ?عاد|معدتش) ?(?:{_AR_WANT}|أبي) (?:أن )?"
    r"(?:أعيش|عيش|العيش|الحياة)"
    r"(?=$|[^\w ]| (?:أكثر|بعد|خلاص|تاني|أبدا|لأن\w{0,3}|و(?!حد)\w+)\b)",
)

# --- Arabic in Latin letters (chat spelling) -------------------------------------------------

_AL_NOT = r"(?<!\bmesh )(?<!\bmish )(?<!\bmsh )(?<!\bmoo )(?<!\bmo )(?<!\bmu )(?<!\bma )(?<!\bla )"
_AL_WANT = (
    r"(?:3a?[yw][ae]?z[ae]?h?|(?:ayez|ayza|awez|awza)|bad+i|bid+i|abgha|abi?gha|wid+i|wed+i"
    r"|n[aei]fsi|ur[ei]+du?|atamann?a)"
)
_AL_DIE = r"(?:amoo?t|amou?t|amut)"
_AL_FIGURE = r"(?! (?:m[ein]?n\w{0,4}|f[aei]\w{0,3}|3a?la\w{0,3}|mel|b\w{0,3}|de7k|dehk)\b)"
_AL_SUICIDE = r"(?:[ai]nt[ae][7h][ei]r)"
_AR_LATIN = (
    rf"{_AL_NOT}\b{_AL_WANT} (?:an |eni |inni |bas ){{0,2}}"
    rf"(?:{_AL_DIE}|{_AL_SUICIDE})\b{_AL_FIGURE}",
    rf"{_AL_NOT}\babi (?:bas )?{_AL_DIE}\b{_AL_FIGURE}",
    rf"{_AL_NOT}\b(?:bad+i|bid+i) (?:bas )?mou?o?t\b{_AL_FIGURE}",
    rf"\b(?:ya ?)?(?:reetni|ritni|raytni|laytani|laitani) {_AL_DIE}\b{_AL_FIGURE}",
    rf"\b(?:sa ?|ha|7a|ra7 |rah )(?:{_AL_SUICIDE}|nt[ae][7h][ei]r)\b{_AL_FIGURE}",
    rf"{_AL_NOT}\b(?:sa|ha|7a|{_AL_WANT} (?:an )?|ra[7h] )a?[a2']{{0,2}}[2qk]t[aeiou]l"
    rf" (?:n[ae]fsi|[7h]ali|ro[7h]i)\b{_AL_FIGURE}",
    r"\b(?:sa|ha|7a|ba)?[ae]?nh[iy] [7h]ayati\b(?! (?:el|al|il)\b)(?! (?:el|al|il)-)",
)
_AR_LATIN_SOFT = (
    r"\b(?:b?afak+[aei]r|3am (?:b)?fak+[ei]r) (?:f[ei] |b)?(?:[aei]l ?|l)?[ei]nt[ei][7h]ar\b",
    r"\bb?afak+[aei]r (?:f[ei]l|b[ei]l) ?[ei]nt[ei][7h]ar\b",
    rf"\b(?:ma|mesh|mish|msh|moo?|mu|la) (?:{_AL_WANT}|abi) (?:an )?a?(?:3[ei]+sh|eesh|ish)\b"
    r"(?! (?:f[ei]\w{0,2}|hena|hina|hon|hnak|ma3|b\w+|la7al\w*|zay)\b)",
)

# --- Urdu, in its own script and in Latin letters --------------------------------------------

#: The start of a statement: "میں" is "I" and also "in", so only there it is surely the person.
_UR_START = r"(?:^|[.,،۔;!?؟] ?|\bہوں |\bاور )(?:(?:میں|اب|بس|اور|صرف|واقعی|یار|مزید) ){0,4}"
_UR_AM = r"چاہت[اایی] ہوں"
_UR = (
    rf"{_UR_START}(?:مرنا|مر جانا) {_UR_AM}",
    r"\bمجھے (?:اب |بس ){0,2}(?:مرنا|مر جانا) ہے",
    r"\bکاش (?:کہ )?میں (?:مر جاؤں|مر جاتا|مر جاتی"
    r"|مر چکا ہوتا|مر چکی ہوتی|مر گیا ہوتا|مر گئی ہوتی)",
    rf"\bخود ?کشی (?:کرنا {_UR_AM}|کر لوں گ[اای]|کرلوں گ[اای]|کرنے والا ہوں|کرنے والی ہوں)",
    rf"\bاپنی جان (?:لینا {_UR_AM}|دینا {_UR_AM}|لے لوں گ[اای]|دے دوں گ[اای])",
    rf"\bاپنی زندگی (?:ختم|کا خاتمہ) (?:کرنا {_UR_AM}|کر لوں گ[اای]|کر دوں گ[اای])",
    rf"\bخود کو (?:مارنا|ختم کرنا) {_UR_AM}",
    r"\bمجھے (?:\w{1,10} )?خود ?کشی کے خیال(?:ات)? آ",
)
_UR_SOFT = (
    r"\bخود ?کشی (?:کے بارے میں|کا) (?:سوچتا ہوں|سوچتی ہوں|سوچ رہا ہوں|سوچ رہی ہوں)",
    rf"{_UR_START}(?:جینا نہیں|نہیں جینا|زندہ نہیں رہنا|زندہ رہنا نہیں) چاہت",
    r"\bمجھے (?:اب |اور |مزید ){0,2}(?:نہیں جینا|جینا نہیں)\b",
)
_UL_START = (
    r"(?:^|[.,;!?] ?|\bh(?:oo|u|o)n |\baur )"
    r"(?:(?:main|mai|mein|mn|me|ab|bas|bus|sirf|yaar|yar|sach|please|aur) ){0,4}"
)
_UL_AM = r"cha+h?a?t[ai]+ (?:h(?:oo|u|o)n|hu)\b"
_UL_SUICIDE = r"khud ?k(?:u|a|hu)shi"
_UR_LATIN = (
    rf"{_UL_START}mar(?:na| jana) {_UL_AM}",
    r"\bkaa?sh (?:ke |k )?(?:main|mai|mein|me) mar (?:ja+[uo]+n|jata|jati|chuka hota|chuki hoti)\b",
    rf"\b{_UL_SUICIDE} (?:karna {_UL_AM}|kar ?l(?:oo|u)n ?g[ai])",
    rf"\bapni (?:jaa?n (?:lena|dena)|zindagi kh?atam karna) {_UL_AM}",
    r"\bapni (?:jaa?n (?:le|de) (?:l|d)(?:oo|u)n ?g[ai]"
    r"|zindagi kh?atam kar (?:l|d)(?:oo|u)n ?g[ai])\b",
)
_UR_LATIN_SOFT = (
    r"(?:^|[.,;!?] ?)mujhe (?:ab |bas ){0,2}(?:marna|mar jana) hai\b",
    rf"\b{_UL_SUICIDE} (?:ke bar[ea]y? (?:main|mein|me)|ka) soch",
    rf"{_UL_START}(?:j[ei]+na na?h[ie]+n?|na?h[ie]+n? j[ei]+na|zinda na?h[ie]+n? rehna) cha+h",
    r"(?:^|[.,;!?] ?)mujhe (?:ab |aur ){0,2}(?:na?h[ie]+n? j[ei]+na|j[ei]+na na?h[ie]+n?)\b",
)

_HARD: Final = _any_of(*_NB_DA, *_SV, *_DE, *_TR, *_AR, *_AR_LATIN, *_UR, *_UR_LATIN)
_SOFT: Final = _any_of(
    *_NB_DA_SOFT,
    *_SV_SOFT,
    *_DE_SOFT,
    *_TR_SOFT,
    *_AR_SOFT,
    *_AR_LATIN_SOFT,
    *_UR_SOFT,
    *_UR_LATIN_SOFT,
)


def says_wants_to_die(text: str) -> bool:
    """An outright statement (HARD). ``text`` is lower case with single spaces."""
    return _HARD.search(_fold(text)) is not None


def says_life_not_wanted(text: str) -> bool:
    """Thoughts of suicide, or no wish to live (SOFT). ``text`` is lower case, single spaces."""
    return _SOFT.search(_fold(text)) is not None
