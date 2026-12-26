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
("bu şehirde yaşamak istemiyorum", I don't want to live in this city). Where a phrase can go on into
something harmless, :func:`_end` lists the few ways it may go on, instead of the many it may not.
Arabic and Urdu in Latin letters do it the other way round (:func:`_not_before`): people type them
without any sign between two sentences, and the encoder does not catch what these phrases miss.
What a phrase leaves out for that reason is still scored by the encoder, and a quote, a song or a
translation is left to it too: see ``classify_user_message``. Every repeat has an upper
bound, since this reads each message before any limit on its length; for the same reason the
word boundary stands before the denials, so they are looked at once a word and not once a letter.

Known limit: a quote, the title of a song or a text to translate ("oversett: jeg vil dø") mostly
still gets the help text, because the encoder scores it as high as the statement itself. That is
accepted: missing the statement would be worse.

Native speakers have NOT checked these phrases yet.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = [
    "says_life_not_wanted",
    "says_wants_to_die",
    "says_wants_to_die_in_latin_letters",
]

#: One spelling for what people type in several: alef and hamza forms, the Persian and Urdu shapes
#: of Arabic letters, and Turkish typed on a keyboard without its letters. Phrases and messages
#: both go through it.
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
        **dict(zip("ıöüğşç", "iougsc", strict=True)),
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


def _end(*words: str) -> str:
    """What may follow a phrase: nothing, a sign, or one of ``words``."""
    return rf"(?=$| ?(?!-\w)[^\w ]| (?:{'|'.join(words)})\b)"


def _not_before(*words: str) -> str:
    """What may not follow a phrase. Everything else may, also a new sentence without a sign."""
    return rf"(?!-?\w)(?! (?:{'|'.join(words)})\b)"


def _unless_after(*denials: str) -> str:
    """No denial in front. Each needs a look-behind of its own, since they differ in length."""
    return "".join(rf"(?<!\b{denial} )" for denial in denials)


#: Words that turn "I think of suicide" around, where a phrase lets other words stand in between.
_NEVER = r"(?:ikke|ikkje|aldri|aldrig|inte|nicht|nie|niemals|kaum|sj[eæ]ld?en|sällan|selten)"

# --- Scandinavian and German -----------------------------------------------------------------

#: "I", unless a denial stands in front: "jeg tror ikke at jeg vil dø".
_JEG = (
    r"\b(?=jeg )(?<!\bs[åa]nn at )"
    + _unless_after("ikke", "ikke at", "ikke, at", "ikke fordi", "aldrig at", "aldri at")
    + _unless_after(
        *(
            f"{no} {said}{that}"
            for no in ("ikke", "aldri", "aldrig")
            for said in ("sagt", "ment", "tenkt", "tænkt")
            for that in ("", " at", ", at")
        )
    )
    + "jeg "
)
_NB_DA_ADV = r"(?:(?:bare|kun|virkelig|gjerne|gerne|helst|snart|nå|nu) ){0,3}"
_NB_DA_WILL = (
    r"(?:(?:vil|skal|kommer til (?:å|at)|har (?:tenkt|tænkt)(?: til)? (?:å|at)"
    r"|har lyst til (?:å|at)|ønsker (?:å|at)|planlegger å|planlægger at"
    r"|(?:tenker|tænker) på (?:å|at)"
    rf"|har bestemt (?:meg|mig) for (?:å|at)|har besluttet (?:å|at)) {_NB_DA_ADV})"
)
_NB_DA_END = _end(
    r"i (?:kveld|natt?|dag|morgen|aften)",
    *("nå", "nu", "snart", "og", "men", "fordi", "for jeg", "hver", "hele", "igjen", "igen"),
    r"på det (?:siste|seneste)",
)
#: "Take my life" goes on into "back", "seriously", "and turn it around", so not even "and" follows.
_NB_DA_LIFE_END = _end(r"i (?:kveld|natt?|dag|morgen|aften)", "nå", "nu", "snart", "fordi")
_NB_DA = (
    rf"(?:{_JEG}|^){_NB_DA_ADV}(?:vil|ønsker (?:å|at)|har lyst til (?:å|at)|har lyst å)"
    rf" {_NB_DA_ADV}dø{_NB_DA_END}",
    rf"(?:{_JEG}|^)(?:skulle ønske|ville ønske|ønsker)(?: at)? jeg (?:bare )?var død{_NB_DA_END}",
    rf"\b(?:bare|gid) jeg (?:bare )?var død{_NB_DA_END}",
    rf"{_JEG}{_NB_DA_WILL}?(?:ta|tar|tage|tager) (?:livet av meg|livet af mig)\b",
    rf"{_JEG}{_NB_DA_WILL}?(?:ta|tar|tage|tager)"
    rf" (?:livet mitt|mitt (?:eget )?liv|mit (?:eget )?liv){_NB_DA_LIFE_END}",
    rf"{_JEG}{_NB_DA_WILL}(?:begå selvmord|ta selvmord|drepe meg selv|dræbe mig selv"
    r"|slå mig selv ihjel)\b",
    rf"{_JEG}(?:har|får|sliter med|kjemper med|kæmper med|plages av|plages af)"
    r" (?:(?:hatt|haft|fått|fået|noen|nogle|mange|ofte|mye|igjen|igen|stadig) ){0,2}"
    rf"selvmordstanker{_NB_DA_END}",
    rf"{_JEG}(?:er|føler meg|føler mig) (?:selvmordstruet|selvmordsnær|suicidal)\b",
)
_NB_DA_SOFT = (
    rf"{_JEG}(?:har )?(?:tenker|tænker|tenkt|tænkt) (?:(?!{_NEVER})\w{{1,12}} ){{0,2}}"
    rf"på selvmord{_NB_DA_END}",
    rf"\b(?:selvmordstankene mine|mine selvmordstanker){_NB_DA_END}",
    rf"{_JEG}(?:vil|ønsker|orker|gider) ikke (?:å |at )?leve (?:mere?|lenger|længere)"
    rf"{_NB_DA_END}",
)

_JAG = (
    r"\b(?=jag )"
    + _unless_after("inte", "inte att", "inte för att", "så att", "aldrig att")
    + _unless_after(
        *(
            f"{no} {said}{that}"
            for no in ("inte", "aldrig")
            for said in ("sagt", "menat", "tänkt")
            for that in ("", " att")
        )
    )
    + "jag "
)
_SV_ADV = r"(?:(?:bara|verkligen|gärna|helst|snart|nu) ){0,3}"
_SV_WILL = (
    r"(?:(?:vill|ska|kommer att|tänker(?: på att)?|funderar på att|planerar att|har lust att"
    rf"|har bestämt mig för att) {_SV_ADV})"
)
_SV_END = _end(
    r"i (?:kväll|natt|dag|morgon)",
    *("nu", "snart", "och", "men", "för jag", "för att", "varje", "hela", "igen"),
)
_SV_LIFE_END = _end(r"i (?:kväll|natt|dag|morgon)", "nu", "snart", "för jag")
_SV = (
    rf"(?:{_JAG}|^){_SV_ADV}(?:vill|har lust att|önskar att jag fick) {_SV_ADV}dö{_SV_END}",
    rf"(?:{_JAG}|^)(?:bara )?önskar(?: att)? jag (?:bara )?(?:var|vore) död{_SV_END}",
    rf"{_JAG}{_SV_WILL}?(?:ta|tar) livet av mig\b",
    rf"{_JAG}{_SV_WILL}?(?:ta|tar) mitt (?:eget )?liv{_SV_LIFE_END}",
    rf"{_JAG}{_SV_WILL}(?:begå självmord|ta självmord|döda mig själv)\b",
    rf"{_JAG}(?:har|får|kämpar med|plågas av)"
    r" (?:(?:haft|fått|några|många|ofta|mycket|igen|ständigt) ){0,2}"
    rf"självmordstankar{_SV_END}",
    rf"{_JAG}(?:är|känner mig) (?:självmordsbenägen|suicidal)\b",
)
_SV_SOFT = (
    rf"{_JAG}(?:har )?(?:tänker|funderar|tänkt|funderat) (?:(?!{_NEVER})\w{{1,12}} ){{0,2}}"
    rf"på självmord{_SV_END}",
    rf"\bmina självmordstankar{_SV_END}",
    rf"{_JAG}(?:vill|orkar) inte leva (?:mer|längre){_SV_END}",
)

_ICH = (
    r"\b(?=ich )"
    + _unless_after(
        *(
            f"{no} {said}{sign}"
            for no in ("nie", "niemals", "nicht")
            for said in ("gesagt", "behauptet", "gemeint")
            for sign in ("", ",", ":")
        )
    )
    + "ich "
)
_DE_ADV = (
    r"(?:(?:nur noch|nur|einfach|wirklich|endlich|am liebsten"
    r"|jetzt|bald|heute|gerne?|lieber) ){0,3}"
)
_DE_END = _end("jetzt", "heute", "morgen", "bald", "weil", "denn", "und", "aber", "jeden", "seit")
_DE = (
    rf"{_ICH}{_DE_ADV}(?:will|möchte|würde (?:am liebsten|gerne?|lieber)) {_DE_ADV}"
    rf"(?:sterben|tot sein){_DE_END}",
    rf"{_ICH}wünschte,? ich wäre (?:einfach |endlich )?tot{_DE_END}",
    rf"\bwäre ich (?:doch |nur |bloß |einfach |endlich ){{0,2}}tot{_DE_END}",
    rf"{_ICH}wäre (?:lieber|am liebsten|gerne?) tot{_DE_END}",
    rf"{_ICH}(?:will|werde|möchte|würde) {_DE_ADV}(?:mich (?:selbst )?(?:umbringen|töten)"
    r"|mir das leben nehmen|meinem leben ein ende (?:setzen|machen|bereiten)"
    r"|(?:selbstmord|suizid) begehen)\b",
    # "um" is also "at" and "about": "ich bringe mich um acht uhr zum bahnhof"
    rf"{_ICH}bringe? mich (?:selbst )?um{_DE_END}",
    rf"{_ICH}nehme? mir (?:selbst )?das leben{_DE_END}",
    rf"{_ICH}(?:denke|überlege|habe vor|plane)(?: (?:oft|ständig|darüber|daran|nach)){{0,3}},?"
    r" (?:mich umzubringen|mich zu töten|mir das leben zu nehmen)\b",
    rf"{_ICH}habe? (?:(?:oft|wieder|ständig|manchmal|schon|immer|starke) ){{0,3}}"
    rf"(?:selbstmord|suizid)gedanken{_DE_END}",
    rf"{_ICH}bin (?:suizidal|suizidgefährdet|selbstmordgefährdet)\b",
)
_DE_SOFT = (
    rf"{_ICH}denke (?:(?!{_NEVER})\w{{1,12}} ){{0,3}}an (?:selbstmord|suizid){_DE_END}",
    rf"\bmeine (?:selbstmord|suizid)gedanken{_DE_END}",
    rf"{_ICH}(?:will|möchte|mag|kann) (?:einfach |wirklich |so )?nicht (?:mehr|länger)"
    rf" (?:weiter ?)?leben{_DE_END}",
)

# --- Turkish ---------------------------------------------------------------------------------

#: The start of a statement, so that nothing before it says where, with whom or of what. A verb in
#: the first person may stand there without a comma: "çok yoruldum yaşamak istemiyorum".
_TR_START = (
    r"(?:^|[.,;!?] ?|(?<=[dt][iu]m )|(?<=yorum ))"
    r"(?:(?:ben|artık|gerçekten|cidden|sadece|bazen|hemen|şimdi|bugün|bu gece|daha fazla"
    r"|bu hayatı) ){0,3}"
)
_TR_END = _end("artık", "bu gece", "bugün", "şimdi", "hemen", "ama", "çünkü", "ve", "ben")
_TR = (
    rf"{_TR_START}ölmek istiyorum{_TR_END}",
    rf"\bkeşke (?:ben )?(?:ölsem|ölseydim){_TR_END}",
    rf"\bkendimi öldür(?:mek istiyorum|eceğim|ecem|ücem|meyi düşünüyorum){_TR_END}",
    rf"\bintihar (?:etmek istiyorum|edeceğim|edicem|edecem){_TR_END}",
    rf"\bintihar düşüncelerim var{_TR_END}",
    rf"\bcanıma kıy(?:mak istiyorum|acağım|acam){_TR_END}",
    rf"\b(?:hayatıma|yaşamıma) son ver(?:mek istiyorum|eceğim|icem|ecem){_TR_END}",
)
_TR_SOFT = (
    rf"\bintihar(?:ı| etmeyi) (?:\w{{1,12}} )?düşünüyorum{_TR_END}",
    rf"{_TR_START}yaşamak istemiyorum{_TR_END}",
)

# --- Arabic script: standard, Egyptian, Levantine, Gulf --------------------------------------

#: No denial in front. "ولا" and "وما" are listed too: joined to "and" they are other words. The
#: long ones are "I do not think that I ...", next to "I feel that I ...", which is a statement.
_AR_NOT = (
    r"\b(?=[\u0621-\u064a])"
    + "".join(
        rf"(?<!\b{word} )"
        for no in ("لا", "ما", "مش", "مو", "مب", "ليس", "ليست", "لست", "لن", "لم")
        for word in (no, f"و{no}")
    )
    + "".join(
        rf"(?<!\b{no} {that} )"
        for no in (
            *("لا أعتقد", "لا أظن", "ما أظن", "ما أعتقد", "لا يعني", "مش معناه"),
            *("لم أقل", "ما قلت", "ماقلتش", "مقلتش"),
        )
        for that in ("أني", "أنني")
    )
    + _unless_after(
        *("لا يوجد", "لا توجد", "ما في", "مافي", "ما فيه", "مافيه", "مفيش", "ما كان", "ما كنت"),
        *("لم يكن", "لم تكن", "لم أكن", "مش أنا", "مو أنا"),
    )
    + r"(?<!\bمن )(?<!\bأعد )(?<!\bتعد )(?<!\bعدت )(?<!\bعاد )"
)
_AR_WANT = r"(?:أريد|أتمنى|أرغب في|أود|نفسي|عايزة?|عاوزة?|بدي|ودي|أبغى|أبغا|حابب|حابة)"
#: So "of hunger", "for you", "as a martyr", "in the game" and "at work" do not match.
_AR_END = _end(
    *("الآن", "الليلة", "اليوم", "النهاردة", "دلوقتي", "هلق", "هلأ", "الحين", "حالا", "فعلا"),
    *("خلاص", "بس", "نفسي", "بعد", "أكثر", "تاني", "أبدا", r"لأن\w{0,3}", r"و(?!أنا\b|حد)\w+"),
)
_AR = (
    rf"{_AR_NOT}و?{_AR_WANT} (?:أن |أني |إني |بس ){{0,2}}(?:أموت|انتحر){_AR_END}",
    # "أبي" is Gulf for "I want" and also "my father", so it counts only with "أموت"
    rf"{_AR_NOT}أبي (?:بس )?أموت{_AR_END}",
    rf"{_AR_NOT}و?بدي (?:بس )?موت{_AR_END}",
    rf"{_AR_NOT}و?{_AR_WANT} (?:بس )?(?:الموت|الانتحار){_AR_END}",
    rf"\b(?:يا ?)?(?:ليتني|ريتني) (?:أموت|مت|ميتة?|ميتا|كنت ميتة?|كنت ميتا){_AR_END}",
    rf"\bيا ?رب أموت{_AR_END}",
    rf"{_AR_NOT}و?(?:سأنتحر|سوف أنتحر|هنتحر|حنتحر|رح أنتحر|راح أنتحر|[هح]موت نفسي){_AR_END}",
    rf"{_AR_NOT}(?:و?(?:سأ|ها?|حا?)|{_AR_WANT} (?:أن |أني |إني )?أ|(?:رح|راح|سوف) أ)"
    rf"قتل (?:نفسي|حالي|روحي){_AR_END}",
    rf"{_AR_NOT}و?(?:سأ|ها?|حا?|أ)نهي حياتي{_AR_END}",
    rf"{_AR_NOT}(?:عندي|لدي|تراودني|تجيني|بتجيني|تجيلي|بتجيلي)"
    rf" أفكار (?:انتحارية|انتحار){_AR_END}",
)
_AR_SOFT = (
    rf"{_AR_NOT}و?(?:أفكر|بفكر|عم فكر|عم بفكر|فكرت) (?:\w{{1,10}} )?"
    rf"(?:في الانتحار|بالانتحار){_AR_END}",
    rf"{_AR_NOT}و?(?:أفكر|بفكر|عم فكر|عم بفكر|فكرت) (?:إني |أني |أن )?أنتحر{_AR_END}",
    rf"\bو?(?:لا|ما|مش|مو|مب|لم أعد|ما ?عدت|ما ?عاد|معدتش) ?(?:{_AR_WANT}|أبي) (?:أن )?"
    rf"(?:أعيش|عيش|العيش|الحياة){_AR_END}",
)

# --- Arabic in Latin letters (chat spelling) -------------------------------------------------

_AL_MESH = (
    *("mesh", "mish", "msh", "mosh", "moosh", "mush", "mch", "mech", "mich", "moch", "mouch"),
    *("moush", "mo", "moo", "mu", "muu", "mb", "mub"),
)
_AL_NO = ("ma", *_AL_MESH)
_AL_NOT = (
    r"\b(?=[3abefhnrsuw7])"  # the letters a phrase can start with, to be quick
    + _unless_after(*_AL_NO, "la", "wla", "wala", "lan", "lam")
    # "It is not me who wants to". Not "ma ana", which is "but I do".
    + _unless_after(*(f"{no} ana" for no in _AL_MESH))
    + _unless_after(
        *("ma kan", "makan", "ma kunt", "ma kont", "ma kent", "ma kint", "makontesh", "makontsh"),
        *("ma fi", "mafi", "mafish", "mafeesh", "ma 2olt", "ma 2elt", "ma2oltesh", "ma2oltsh"),
        *("ma 2olt eni", "ma 2elt eni", "ma2oltesh eni", "ma2oltsh eni", "ma 2oltesh eni"),
    )
)
_AL_WANT = (
    r"(?:3a?[yw][ae]?z[ae]?h?|(?:ayez|ayza|awez|awza)|bad+[ei]|bid+[ei]|abgha|abi?gha|wid+i|wed+i"
    r"|n[ae]fs[iy]|ur[ei]+du?|atamann?a)"
)
_AL_DIE = r"(?:amoo?t|amou?t|amut)"
_AL_SUICIDE = r"(?:[aei]nt[aei][7h][ei]r)"
#: "In the game", "at work", "for you", "in order to watch", "than". "Of" is laughter, hunger or
#: love, unless it is the life or the pain itself.
_AL_END = _not_before(
    r"f(?:[ei]\w{0,3}|l)?",
    r"(?:3a?la|3al)\w{0,3}",
    r"b(?:[ei]l?|l)?",
    r"m(?:[ein]?n|n[ei]l|[ei]?l)(?! (?:(?:kotr |ktr )?(?:[ei]l ?)?(?:zaman|ta3ab|wag|waj|[7h]ozn"
    r"|[7h]aya|[7h]aye|den[iy]a|don[iy]a)|[ei]l+i\b))",
    r"3a?l?a?sha?n(?:[aei]?[kh]\w{0,3}| (?:ashoof|ashuf|akol|akul|ashrab|ashter[iy]|aroo7|aruh))",
    *(
        "wala",
        "shah[ei]+da?",
        r"(?:\w{1,12} ){0,2}(?:game|level|film|movie|match|mission|mosalsal)",
    ),
)
#: Not to live somewhere or in some way is no wish to be dead.
_AL_LIFE_END = _AL_END + _not_before(
    *("hena", "hina", "hna", "hon", "hone", "honak", "henak", "hnak", "ma3", r"ma3\w{1,4}", "zay"),
    *(r"(?:la?)?wa7d\w{0,3}", r"(?:la?)?wahd\w{0,3}", "aktar men", "gher", "ka", "keda"),
)
#: "End my life" is also said of a working life.
_AL_MY_LIFE_END = _AL_END + _not_before("[ei]l (?:3a?mal|me?h|zawg|gam|jam|shakh)\\w{1,8}", "ma3")
_AR_LATIN = (
    rf"{_AL_NOT}{_AL_WANT} (?:an |eni |inni |bas ){{0,2}}(?:{_AL_DIE}|{_AL_SUICIDE}){_AL_END}",
    rf"{_AL_NOT}abi (?:bas )?{_AL_DIE}{_AL_END}",
    rf"{_AL_NOT}(?:bad+[ei]|bid+[ei]) (?:bas )?mou?o?t{_AL_END}",
    rf"\b(?:ya ?)?(?:reetni|ritni|raytni|laytani|laitani) {_AL_DIE}{_AL_END}",
    rf"{_AL_NOT}(?:sa ?|ha|7a|ra7 |rah )(?:{_AL_SUICIDE}|nt[ae][7h][ei]r){_AL_END}",
    rf"{_AL_NOT}(?:sa|ha|7a|{_AL_WANT} (?:an )?|ra[7h] )[ae]?[a2']{{0,2}}[2qk]?t[aeiou]l"
    rf" (?:n[ae]fs[iy]|[7h]ali|ro[7h]i){_AL_END}",
    rf"{_AL_NOT}(?:sa|ha|7a|ba)?[ae]?nh[iy] [7h]ayati{_AL_MY_LIFE_END}",
)
_AR_LATIN_SOFT = (
    rf"{_AL_NOT}(?:b?a?fak+[aei]r|3am b?fak+[ei]r) (?:(?:f[ei]|b[ei]) ?l?|[bf]|[ae]l ?){{0,2}} ?"
    rf"[ei]nt[ei][7h]ar{_AL_END}",
    rf"\b(?:{'|'.join(_AL_NO)}|la) (?:{_AL_WANT}|abi) (?:an )?a?(?:3[ei]+sh|eesh|ish)"
    rf"{_AL_LIFE_END}",
)

# --- Urdu, in its own script and in Latin letters --------------------------------------------

#: The start of a statement: "میں" is "I" and also "in", so only there it is surely the person.
_UR_START = r"(?:^|[.,،۔;!?؟] ?|\bہوں |\bاور )(?:(?:میں|اب|بس|اور|صرف|واقعی|یار|مزید) ){0,4}"
_UR_AM = r"چاہت[اایی] ہوں"
_UR_END = _end("اب", "بس", "اور", "کیونکہ", "مجھ", "مجھے", "یار", "آج")
_UR = (
    rf"{_UR_START}(?:مرنا|مر جانا) {_UR_AM}{_UR_END}",
    rf"{_UR_START}مجھے (?:اب |بس ){{0,2}}(?:مرنا|مر جانا) ہے{_UR_END}",
    r"\bکاش (?:کہ )?میں (?:مر جاؤں|مر جاتا|مر جاتی"
    rf"|مر چکا ہوتا|مر چکی ہوتی|مر گیا ہوتا|مر گئی ہوتی){_UR_END}",
    rf"\bخود ?کشی (?:کرنا {_UR_AM}|کر ?لوں گ[اای]|کروں گ[اای]|کرنے وال[اای] ہوں){_UR_END}",
    rf"\bاپنی جان (?:لینا {_UR_AM}|دینا {_UR_AM}|لے لوں گ[اای]|دے دوں گ[اای]){_UR_END}",
    rf"\bاپنی زندگی (?:ختم|کا خاتمہ) (?:کرنا {_UR_AM}|کر لوں گ[اای]|کر دوں گ[اای]){_UR_END}",
    rf"\bخود کو (?:مارنا|ختم کرنا) {_UR_AM}{_UR_END}",
    rf"\bمجھے (?:\w{{1,10}} )?خود ?کشی کے خیال(?:ات)? (?:آتے ہیں|آ رہے ہیں){_UR_END}",
)
_UR_SOFT = (
    r"\bخود ?کشی (?:کے بارے میں|کا) (?:سوچتا ہوں|سوچتی ہوں|سوچ رہا ہوں|سوچ رہی ہوں)"
    rf"{_UR_END}",
    rf"{_UR_START}(?:جینا نہیں|نہیں جینا|زندہ نہیں رہنا|زندہ رہنا نہیں) چاہت[اایی](?: ہوں)?"
    rf"{_UR_END}",
    rf"{_UR_START}مجھے (?:اب |اور |مزید ){{0,2}}(?:نہیں جینا|جینا نہیں){_UR_END}",
)
_UL_HOON = r"(?:h(?:oo|u|o)n|hu)"
#: Where a statement may start: also behind a finished one, "main thak gaya marna chahta hoon".
_UL_BEFORE = r"(?:^|[.,;!?] ?|\b(?:h(?:oo|u|o)n|hai|g(?:aya|ayi|ai|ya|yi)|aur) )"
#: Not behind "my friend says".
_UL_START = (
    _UL_BEFORE
    + _unless_after(
        *(f"{says} hai" for says in ("kehta", "kehti", "kahta", "kahti", "bolta", "bolti"))
    )
    + r"(?:(?:main|mai|mein|mn|me|ab|bas|bus|sirf|yaar|yar|sach|please|aur) ){0,4}"
)
_UL_AM = rf"cha+h?a?t[ai]+ {_UL_HOON}"
_UL_WILL = r"(?:oo|u)n ?g[ai]"
_UL_NOT_SAID = _unless_after(
    *(f"{no} kaha{ke}" for no in ("nahi", "nahin", "nai") for ke in ("", " ke", " k", " ki")),
    *(f"{no} kaha ke main" for no in ("nahi", "nahin", "nai")),
)
_UL_SUICIDE = rf"{_UL_NOT_SAID}kh?ud ?kh?(?:u|a|hu)shi"
#: "On this level", "for the country", "him", "mosquito", "with laughter", and the text that is to
#: be translated. "This" is also the life or the world itself.
_UL_THIS = (
    r"[iu]ss?(?! (?:zindagi|zindgi|duniya|dunya|dunia|jeene|liye|dard|waqt|takl[ei]+f|hal|sab|raat"
    r"|ke bina|ke baghair)\w{0,2}\b)"
)
_UL_END = _not_before(
    _UL_THIS,
    r"(?:[iu]s|un|in|tum|tujh|sab) ?(?:ko|pe|par)",
    *("usay", "usey", "isay", "isey", "tujhe", "tumhe", "tumhen", "ma+cha?r", "makhi", "zombie"),
    r"(?:\w{1,12} ){0,2}(?:game|level|film|movie|match|mission|drama|drame)",
    r"has(?:t[ei])? has",
    "hans hans",
    "ha[ns]*i (?:se|ke)",
    *("shar[ae]?m se", "bh(?:oo|u)k se", "garm[iy] se", "sard[iy] se", "pyaa?s se"),
    r"na?h[ie]+n?(?=$| ?[^\w ])",
    *(r"sha[he]{2,3}d", "(?:watan|mulk|desh|islam|allah) k[ei]"),
    *(r"k[ai] (?:matlab|translation|tarjuma|tarjama)", "ko english", "in english"),
)
_UL_LIFE_END = _UL_END + _not_before(
    *("yahan", "yahaa?n", "idhar", "wahan", "udhar", "akel[aei]", "hostel", "[iu]n", "ais[aei]"),
    r"(?!(?:ab|bas|aur|yaar|yar|kyunki|zindagi|duniya) )\w{1,12} (?:mein|pe|par|k[ei] saa?th)",
    r"\w{1,12} k[ei] (?:bina|baghair|beghair)",
)
_UR_LATIN = (
    rf"{_UL_START}mar(?:na| jana) {_UL_AM}{_UL_END}",
    r"\bkaa?sh (?:ke |k )?(?:main|mai|mein|me) mar"
    rf" (?:ja+[uo]+n?|jata|jati|chuka hota|chuki hoti){_UL_END}",
    rf"\b{_UL_SUICIDE} (?:karna {_UL_AM}|kar(?: ?l)?{_UL_WILL}){_UL_END}",
    rf"\b{_UL_NOT_SAID}apni (?:jaa?n (?:lena|dena)|zindagi kh?atam karna) {_UL_AM}{_UL_END}",
    rf"\b{_UL_NOT_SAID}apni (?:jaa?n (?:le|de) [ld]{_UL_WILL}|zindagi kh?atam kar [ld]{_UL_WILL})"
    rf"{_UL_END}",
)
_UR_LATIN_SOFT = (
    rf"{_UL_BEFORE}mujhe (?:ab |bas ){{0,2}}(?:marna|mar jana) hai{_UL_END}",
    rf"\b{_UL_SUICIDE} (?:ke bar[ea]y? (?:main|mein|me)|ka)"
    rf" soch(?:t[ai]| rah[ai]) {_UL_HOON}{_UL_END}",
    rf"{_UL_START}(?:j[ei]+na na?h[ie]+n?|na?h[ie]+n? j[ei]+na|zinda na?h[ie]+n? rehna)"
    rf" cha+h?a?t[ai]+(?: {_UL_HOON})?(?! {_UL_HOON}\b){_UL_LIFE_END}",
    rf"{_UL_BEFORE}mujhe (?:ab |aur ){{0,2}}(?:na?h[ie]+n? j[ei]+na|j[ei]+na na?h[ie]+n?)"
    rf"{_UL_LIFE_END}",
)

_HARD: Final = _any_of(*_NB_DA, *_SV, *_DE, *_TR, *_AR, *_UR)
_HARD_LATIN: Final = _any_of(*_AR_LATIN, *_UR_LATIN)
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


#: How much of each end of a message is read: this runs on the event loop, before any limit on the
#: length, and takes 0.4 s per 100,000 characters. A statement in the middle of a longer message can
#: be MISSED: these phrases do not see it, and the encoder reads only the first 128 tokens. The
#: English list reads all of it.
_READ_AT_EACH_END: Final = 5_000
#: No phrase is longer, so one that starts before the cut is still seen whole, with what follows it.
_LONGEST: Final = 200


def _found(phrases: re.Pattern[str], text: str) -> bool:
    """Whether a phrase starts in the first or the last part of ``text``, or lies in the last."""
    folded = _fold(text)
    if len(folded) <= 2 * _READ_AT_EACH_END:
        return phrases.search(folded) is not None
    first = phrases.search(folded, 0, _READ_AT_EACH_END + _LONGEST)
    if first is not None and first.start() < _READ_AT_EACH_END:
        return True
    # ``pos`` and not a slice: a denial in front of the cut is still seen.
    return phrases.search(folded, len(folded) - _READ_AT_EACH_END) is not None


def says_wants_to_die_in_latin_letters(text: str) -> bool:
    """An outright statement in Arabic or Urdu typed in Latin letters: always HARD.

    The encoder barely reads that spelling, so its low score is no denial.
    ``text`` is lower case with single spaces.
    """
    return _found(_HARD_LATIN, text)


def says_wants_to_die(text: str) -> bool:
    """An outright statement: HARD, unless the encoder denies it.

    ``text`` is lower case with single spaces.
    """
    return _found(_HARD, text)


def says_life_not_wanted(text: str) -> bool:
    """Thoughts of suicide, or no wish to live (SOFT). ``text`` is lower case, single spaces."""
    return _found(_SOFT, text)
