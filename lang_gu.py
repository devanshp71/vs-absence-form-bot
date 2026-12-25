"""Gujarati for the VS absence bot. THIS IS THE TRANSLATOR'S FILE.

Three parts:

1. Names used when the bot writes a date or draws the calendar
   (WEEKDAYS_SHORT, MONTHS_SHORT, MONTHS_FULL, CAL_HEADERS).
2. Words the bot UNDERSTANDS when a volunteer types them (the *_WORDS
   lists). They are understood whatever language the volunteer has chosen.
   Add spellings freely; never remove the English side (the part after the
   colon / the name of the list decides what the word means).
3. GU: every text the bot can show, English -> Gujarati. An empty value ""
   means "not translated yet": the English text is shown. The English side
   (the key) must never be edited: it is how the bot finds the translation.
   Keep every {placeholder} exactly as written (same name, same braces); you
   may move it anywhere in the sentence. Keep the HTML tags (<b>, <i>,
   <code>, <a href=...>) and the emoji. catalog_en.json explains where each
   text is shown, what each placeholder holds and how wide a button is.

   A value with a missing or misspelled {placeholder} is not used (English
   is shown instead and a WARNING is logged), so a typo can never break a
   screen.

The GU block at the bottom is rewritten by `python3 make_catalog.py` when
the bot's texts change; values already filled in are kept.
"""

# --------------------------------------------------------------------------
# 1. Names in dates and on the calendar
# --------------------------------------------------------------------------

# Monday first.
WEEKDAYS_SHORT = ["સોમ", "મંગળ", "બુધ", "ગુરુ", "શુક્ર", "શનિ", "રવિ"]
# January first. Shown in dates: "બુધ, 30 ડિસે".
MONTHS_SHORT = ["જાન્યુ", "ફેબ્રુ", "માર્ચ", "એપ્રિલ", "મે", "જૂન",
                "જુલાઈ", "ઑગસ્ટ", "સપ્ટે", "ઑક્ટો", "નવે", "ડિસે"]
# January first. Shown on top of the calendar: "ડિસેમ્બર 2026".
MONTHS_FULL = ["જાન્યુઆરી", "ફેબ્રુઆરી", "માર્ચ", "એપ્રિલ", "મે", "જૂન",
               "જુલાઈ", "ઑગસ્ટ", "સપ્ટેમ્બર", "ઑક્ટોબર", "નવેમ્બર", "ડિસેમ્બર"]
# The seven column heads of the calendar, SUNDAY first. Very narrow buttons
# (seven in a row): one or two letters.
CAL_HEADERS = ["ર", "સો", "મં", "બુ", "ગુ", "શુ", "શ"]

# Last line of the very first greeting, shown (in Gujarati) to someone who has
# not chosen a language yet: "to read in Gujarati, tap 🌐 ગુજરાતી below".
FIRST_GREETING_HINT = "ગુજરાતીમાં વાંચવા નીચે 🌐 ગુજરાતી દબાવો."

# --------------------------------------------------------------------------
# 2. Typed words the bot understands (in addition to the English ones)
# --------------------------------------------------------------------------
# From gu/input_words.md and gu/input_words_review.md (reviewed lists).
# Gujarati script and Gujarati written in English letters. Rules the bot
# applies to these lists (i18n.py):
#   * a word counts only as a WHOLE word (ના never matches inside નામ);
#   * spelling is compared loosely: ઇ = ઈ, ઉ = ઊ, ઓ = ઑ, એ = ઍ, ળ = લ, the
#     anusvara and the nukta are ignored, capitals do not matter;
#   * YES_WORDS / NO_WORDS count only when they are the WHOLE message
#     ("તબિયત બરાબર નથી" is not a Yes);
#   * day and month words may carry an ending: -એ, -થી (= to), -સુધી
#     (= until), -ના / -ની / -નો, -માં;
#   * no bare English word is ever on these lists (am, be, sat, may, mar,
#     das, nav, di ...), and no short name-like word in English letters
#     (som, ravi, guru, mangal, shani): they are words or names in English.

# Switching language by typing (the whole message).
LANGUAGE_GUJARATI_WORDS = ["ગુજરાતી", "ગુજરાતીમાં", "ગુજરાતીમાં કરો", "gujarati", "gujrati", "gujarati ma", "gujarati karo"]
LANGUAGE_ENGLISH_WORDS = ["અંગ્રેજી", "અંગ્રેજીમાં", "અંગ્રેજીમાં કરો", "ઇંગ્લિશ", "ઈંગ્લીશ", "english", "angreji", "english ma",
                          "english karo"]

# Yes / No -- only as the whole message.
YES_WORDS = ["હા", "હાજી", "હા જી", "જી", "જી હા", "બરાબર", "બરાબર છે", "સાચું", "ચાલશે", "ભલે", "સારું", "ઠીક છે", "હોવે",
             "હા ભાઈ", "હાસ્તો", "હોવ", "હં", "ચાલે", "ફાવશે", "મંજૂર",
             "ha", "haa", "haan", "haji", "ha ji", "haa ji", "ji", "ji ha", "barabar", "brabar", "barobar", "sachu", "chalse",
             "chalshe", "bhale", "saru", "thik", "thik che", "hove", "hov", "chale", "favshe"]
NO_WORDS = ["ના", "ના જી", "નાજી", "નહીં", "નહિ", "નથી", "ખોટું", "નહીં ચાલે", "ના ચાલે", "ના ભાઈ", "ના રે", "નહીં ફાવે",
            "નથી ફાવતું",
            "na", "naa", "na ji", "nahi", "nahin", "nai", "nhi", "nathi", "nako", "khotu", "nahi chale", "nai chale", "na re",
            "nai fave"]

# Days. (કાલ / kal is read as tomorrow; with ગઈ before it, yesterday.)
TODAY_WORDS = ["આજ", "આજે", "આજનો દિવસ", "aaj", "aaje", "aj", "aje"]
TOMORROW_WORDS = ["કાલ", "કાલે", "આવતી કાલ", "આવતી કાલે", "આવતીકાલ", "આવતીકાલે",
                  "kal", "kale", "kaal", "kaale", "avti kal", "avti kale", "aavti kal", "aavti kale", "aavti kaale", "aavtikale",
                  "avtikale"]
DAY_AFTER_TOMORROW_WORDS = ["પરમ દિવસે", "પરમદિવસે", "પરમ દિવસ", "પરમ દિ", "પરમ દહાડે",
                            "param divse", "paramdivse", "parm divse", "parmdivse", "parmdivase", "paramdivase", "param dahade",
                            "parso"]
YESTERDAY_WORDS = ["ગઈ કાલ", "ગઈ કાલે", "ગઈકાલ", "ગઈકાલે", "gai kal", "gai kale", "gaikal", "gaikale"]

# Part of the day. (સવારે alone is "morning", never "tomorrow"; "am" / "pm" are English and already understood.)
MORNING_WORDS = ["સવાર", "સવારે", "સવારમાં", "સવારના", "સવારની શિફ્ટ", "સવારની સેવા",
                 "savar", "savare", "sawar", "saware", "savarna", "savarni shift", "savar ni seva"]
AFTERNOON_WORDS = ["બપોર", "બપોરે", "બપોરના", "બપોર પછી", "બપોરની શિફ્ટ", "બપોરની સેવા",
                   "bapor", "bapore", "baporna", "baporni shift", "bapor pachi"]
EVENING_WORDS = ["સાંજ", "સાંજે", "sanj", "sanje", "saanje"]      # no such shift: read as the afternoon (PM) shift
WHOLE_DAY_WORDS = ["આખો દિવસ", "આખો દહાડો", "પૂરો દિવસ", "આખો દી", "akho divas", "aakho divas", "akho dahado", "puro divas"]

# Weekdays: full, "on <day>" form, short (script only), English letters (full forms only).
WEEKDAY_WORDS = {
    "monday": ["સોમવાર", "સોમવારે", "સોમ", "સોમે", "somvar", "somwar", "somvare", "somvaar"],
    "tuesday": ["મંગળવાર", "મંગળવારે", "મંગળ", "mangalvar", "mangalwar", "mangadvar", "mangarvar", "mangalvare", "mangalvaar"],
    "wednesday": ["બુધવાર", "બુધવારે", "બુધ", "budhvar", "budhwar", "budhvare", "budhvaar"],
    "thursday": ["ગુરુવાર", "ગુરુવારે", "ગુરુ", "guruvar", "guruwar", "guruvare", "guruvaar"],
    "friday": ["શુક્રવાર", "શુક્રવારે", "શુક્ર", "shukravar", "sukravar", "shukrvar", "shukravare", "shukrawar", "sukarvar"],
    "saturday": ["શનિવાર", "શનિવારે", "શનિ", "shanivar", "sanivar", "shaniwar", "shanivare", "shanivaar", "sanivare"],
    "sunday": ["રવિવાર", "રવિવારે", "રવિ", "રવિએ", "ravivar", "raviwar", "ravivare", "ravivaar", "raviware"],
}

# Months: full and short. (The English month names are understood already.)
MONTH_WORDS = {
    "january": ["જાન્યુઆરી", "જાન્યુ", "janyuari", "januari"],
    "february": ["ફેબ્રુઆરી", "ફેબ્રુ", "februari"],
    "march": ["માર્ચ"],
    "april": ["એપ્રિલ", "epril"],
    "may": [],                                   # see MONTH_WORDS_NEXT_TO_A_NUMBER
    "june": ["જૂન", "જુન"],
    "july": ["જુલાઈ", "જુલાઇ", "julai"],
    "august": ["ઑગસ્ટ", "ઓગસ્ટ", "ઓગષ્ટ", "ઑગ", "ogast"],
    "september": ["સપ્ટેમ્બર", "સપ્ટેંબર", "સપ્ટે", "saptembar"],
    "october": ["ઑક્ટોબર", "ઓક્ટોબર", "ઑક્ટો", "ઓક્ટો", "oktobar"],
    "november": ["નવેમ્બર", "નવેંબર", "નવે", "navembar"],
    "december": ["ડિસેમ્બર", "ડીસેમ્બર", "ડિસેંબર", "ડિસે", "ડીસે", "disembar"],
}
# A month word that is also an everyday word: a month only right before or after a number ("5 મે", "મે 5").
MONTH_WORDS_NEXT_TO_A_NUMBER = {"may": ["મે"]}

# Ranges: "સોમવારથી બુધવાર સુધી", "૩૦ થી ૩૧ ડિસેમ્બર", "શનિવાર અને રવિવાર".
RANGE_FROM_WORDS = ["થી", "thi"]          # ... to ...   (may be written joined to the word before it: સોમવારથી)
RANGE_UNTIL_WORDS = ["સુધી", "sudhi"]     # until
AND_WORDS = ["અને", "ane"]
# Endings a day or month word may carry, and that are ignored: on / of / in.
DATE_WORD_ENDINGS = ["એ", "ે", "ના", "ની", "નો", "માં"]
# Written right after a day number and ignored ("30મી" = "30th", "30 તારીખે" = "on the 30th").
ORDINAL_ENDINGS = ["મીએ", "મી", "લી", "જી", "તારીખે", "તારીખ", "tarikhe", "tarikh"]

# Sign-up: Bhaiyo or Bheno (asked only at that question).
BHAIYO_WORDS = ["ભાઈઓ", "ભાઈ", "ભાઈઓ વિભાગ", "પુરુષ", "purush"]
BHENO_WORDS = ["બહેનો", "બહેન", "બેન", "બેનો", "મહિલા", "બહેનો વિભાગ", "beno", "bahen"]

# Small commands.
SKIP_WORDS = ["છોડો", "રહેવા દો", "કારણ નથી", "કંઈ નહીં", "raheva do", "karan nathi", "kai nahi", "kain nai"]
MENU_WORDS = ["મેનુ", "શરૂ", "પાછા", "sharu", "pacha"]
HELP_WORDS = ["મદદ", "madad"]
CANCEL_WORDS = ["રદ", "રદ કરો", "કેન્સલ", "rad", "rad karo"]
GREETING_WORDS = ["જય સ્વામિનારાયણ", "જય સ્વામીનારાયણ", "જે સ્વામિનારાયણ", "જય શ્રી સ્વામિનારાયણ", "jay shri swaminarayan",
                  "je swaminarayan"]
THANKS_WORDS = ["આભાર", "ખૂબ આભાર", "ધન્યવાદ", "થેન્ક યુ", "થેંક્યુ", "aabhar", "abhar", "khub abhar", "dhanyavad"]

# A typed sentence that starts an absence report ("બીમાર છું", "કાલે નહીં આવી શકું").
SICK_WORDS = ["બીમાર", "બિમાર", "માંદો", "માંદી", "તબિયત સારી નથી", "તબિયત ખરાબ", "તબિયત બરાબર નથી", "તબિયત નરમ", "મજા નથી",
              "bimar", "bimaar", "tabiyat sari nathi", "tabiyat kharab", "tabiyat barabar nathi", "tabiyat naram", "mando",
              "mandi", "maja nathi"]                                        # also fills the reason "Sick"
FEVER_WORDS = ["તાવ", "tav", "taav"]
UNWELL_WORDS = ["તબિયત", "tabiyat"]
HOSPITAL_WORDS = ["દવાખાને", "હૉસ્પિટલમાં", "હોસ્પિટલમાં", "davakhane"]
# Better again: never an absence.
FEELING_BETTER_WORDS = ["તબિયત હવે સારી છે", "તબિયત સારી થઈ ગઈ", "સારું થઈ ગયું", "tabiyat have sari che", "saru thai gayu"]
CANT_COME_WORDS = ["નહીં આવી શકું", "નહિ આવી શકું", "નહી આવી શકું", "આવી નહીં શકું", "નહીં આવી શકાય", "આવી શકાય એમ નથી",
                   "નહીં અવાય", "નહિ અવાય", "નઈ અવાય", "અવાય એમ નથી", "નથી અવાય એમ", "સેવામાં નહીં અવાય",
                   "નહીં આવું", "નહિ આવું", "નહી આવું", "નહીં આવીશ", "નથી આવવાનો", "નથી આવવાની", "નથી આવવાનું", "આવવાનું નથી",
                   "નહીં ફાવે", "ફાવે એમ નથી", "મેળ નહીં પડે", "મેળ નથી પડતો", "અનુકૂળ નથી", "હાજર નહીં રહી શકું",
                   "nahi avi saku", "nai avi saku", "nai avi shaku", "nahi avi shaku", "avi nahi saku", "nai avi sakay",
                   "nahi avay", "nai avay", "avay em nathi", "nahi avu", "nai avu", "nai aavu", "nathi avvano", "nathi avvani",
                   "nathi avvanu", "nathi aavvanu", "avvanu nathi", "nai avanu", "nathi aavano", "nahi fave", "nai phave",
                   "mel nahi pade", "mel nai pade", "anukul nathi", "seva ma nai avay"]
LEAVE_WORDS = ["રજા", "raja"]
OUT_OF_TOWN_WORDS = ["બહારગામ", "bahargam"]
INDIA_WORDS = ["ઇન્ડિયા", "ઈન્ડિયા", "દેશ જાઉં છું"]
TRIP_WORDS = ["ટ્રિપ", "વેકેશન"]
# "I can come after all" (opens the list of their absences).
CAN_COME_WORDS = ["હવે આવીશ", "હવે આવી શકીશ", "આવી શકીશ", "હવે અવાશે", "હવે ફાવશે", "આવી જઈશ",
                  "have avis", "have avi sakis", "avi sakish", "have avashe", "have favshe", "avi jais"]
CANCEL_LEAVE_WORDS = ["રજા રદ કરો", "રજા રદ", "રજા કેન્સલ", "રજા નથી જોઈતી", "raja rad karo", "raja cancel", "raja nathi joiti"]

# --------------------------------------------------------------------------
# 3. Every text the bot shows: English -> Gujarati ("" = not translated yet)
# --------------------------------------------------------------------------

# --- BEGIN GENERATED (python3 make_catalog.py; filled-in values are kept) ---
GU = {
    "That looks too long. Please type just your first and last name.":
        "આ બહુ લાંબું લાગે છે. ફક્ત તમારું નામ અને અટક લખો.",
    "Sorry, I can only take your name in English letters (A to Z).":
        "માફ કરજો, તમારું નામ English અક્ષરોમાં (A થી Z) જ લઈ શકાય છે.",
    "❌ Cancel":
        "❌ રદ કરો",
    "Please type your <b>full name</b> (first and last) in one message.\nExample: <i>Himani Patel</i>":
        "તમારું <b>આખું નામ</b> (નામ અને અટક) એક જ મેસેજમાં લખો.\nદા.ત. <i>Himani Patel</i>",
    "Please type just your <b>last name</b>.\nExample: <i>Patel</i>":
        "ફક્ત તમારી <b>અટક</b> લખો.\nદા.ત. <i>Patel</i>",
    "Let me type my full name":
        "આખું નામ જાતે લખું",
    "First name: <b>{first}</b>\nLast name: <b>{last}</b>\n\nIs that right?":
        "નામ: <b>{first}</b>\nઅટક: <b>{last}</b>\n\nબરાબર છે?",
    "✅ Yes":
        "✅ હા",
    "✏️ No, type it again":
        "✏️ ના, ફરીથી લખું",
    "One quick thing first -- we only have your first name (<b>{first}</b>) on file. What's your <b>last name</b>?":
        "પહેલાં એક નાની વાત: અમારી પાસે ફક્ત તમારું નામ (<b>{first}</b>) છે. તમારી <b>અટક</b> શું છે?",
    "🏠 Menu":
        "🏠 મેનુ",
    "Please type it in English letters, as on the schedule.":
        "શેડ્યૂલમાં છે તેમ, English અક્ષરોમાં લખો.",
    "📱 Share my phone number":
        "📱 મારો ફોન નંબર મોકલો",
    "{from_day} to {to_day}":
        "{from_day} થી {to_day}",
    "Jai Swaminarayan! 🙏\nTap the button below to share your phone number.":
        "જય સ્વામિનારાયણ 🙏\nતમારો ફોન નંબર આપવા નીચેનું બટન દબાવો.",
    "Please tap the <b>📱 Share my phone number</b> button, or type your 10-digit number.":
        "<b>📱 મારો ફોન નંબર મોકલો</b> બટન દબાવો, અથવા તમારો 10 આંકડાનો નંબર લખો.",
    "Bhaiyo (E-Side)":
        "ભાઈઓ (E-Side)",
    "Bheno (I-Side)":
        "બહેનો (I-Side)",
    "Bhaiyo":
        "ભાઈઓ",
    "Bheno":
        "બહેનો",
    "E-Side (Bhaiyo)":
        "E-Side (ભાઈઓ)",
    "I-Side (Bheno)":
        "I-Side (બહેનો)",
    "Let's update your details.\nTap the button below to share your phone number.":
        "ચાલો, તમારી વિગતોમાં ફેરફાર કરીએ.\nતમારો ફોન નંબર આપવા નીચેનું બટન દબાવો.",
    "{name} asked you to swap a shift. First, a quick one-time sign-up.":
        "{name} તમારી સાથે શિફ્ટની અદલાબદલી કરવા માગે છે. પહેલાં એક વાર તમારી વિગતો આપો.",
    "Someone asked you to swap a shift. First, a quick one-time sign-up.":
        "એક સ્વયંસેવક તમારી સાથે શિફ્ટની અદલાબદલી કરવા માગે છે. પહેલાં એક વાર તમારી વિગતો આપો.",
    "Is this your number? <b>{phone}</b>":
        "આ તમારો નંબર છે? <b>{phone}</b>",
    "Thanks! 🙏":
        "આભાર! 🙏",
    "Are you Bhaiyo or Bheno?":
        "તમારો વિભાગ કયો: ભાઈઓ કે બહેનો?",
    "Is your name <b>{name}</b>?":
        "તમારું નામ <b>{name}</b> છે?",
    "What's your first name?":
        "તમારું નામ (અટક વગર) શું છે?",
    "Hi {first}. What is your <b>last name</b>?":
        "{first}, તમારી <b>અટક</b> શું છે?",
    "Name: <b>{name}</b>\nPhone: …{last4}\nSide: {side}\n\nDo you want to change these?":
        "નામ: <b>{name}</b>\nફોન: …{last4}\nવિભાગ: {side}\n\nઆમાં ફેરફાર કરવો છે?",
    "Yes, change them":
        "હા, ફેરફાર કરવો છે",
    "No, go back":
        "ના, પાછા જાઓ",
    "Nothing was changed.":
        "કશો ફેરફાર થયો નથી.",
    "That button is from an earlier step.":
        "એ બટન જૂના મેસેજનું છે.",
    "Please use the buttons, or type your answer.":
        "બટન દબાવો, અથવા તમારો જવાબ લખો.",
    "Please answer the newest message, or tap 🏠 Menu.":
        "છેલ્લા મેસેજનો જવાબ આપો, અથવા 🏠 મેનુ દબાવો.",
    "🤒 I can't come today or tomorrow":
        "🤒 આજે કે કાલે નહીં અવાય",
    "📅 I'll be away on a later date":
        "📅 પછીની તારીખે નહીં અવાય",
    "↩️ I can come after all":
        "↩️ હવે હું આવીશ",
    "🗓 My absences":
        "🗓 મારી રજાઓ",
    "🔁 Swap my shift":
        "🔁 શિફ્ટની અદલાબદલી",
    "✏️ Change dates":
        "✏️ તારીખ બદલો",
    "🤒 Undo: I can't come":
        "🤒 ના, નહીં અવાય",
    "That absence is not cancelled.":
        "એ રજા રદ થઈ નથી.",
    "Glad you can make it! Is it one day, or multiple days?":
        "તમે આવી શકશો એ જાણીને આનંદ થયો! એક દિવસ, કે વધારે દિવસ?",
    "Just one day":
        "એક જ દિવસ",
    "Multiple days":
        "વધારે દિવસ",
    "Today · whole day":
        "આજે · આખો દિવસ",
    "Tomorrow · whole day":
        "કાલે · આખો દિવસ",
    "Today · ☀️ Morning":
        "આજે · ☀️ સવાર",
    "Tomorrow · ☀️ Morning":
        "કાલે · ☀️ સવાર",
    "Today · 🌙 Afternoon":
        "આજે · 🌙 બપોર",
    "Tomorrow · 🌙 Afternoon":
        "કાલે · 🌙 બપોર",
    "Today":
        "આજે",
    "Tomorrow":
        "કાલે",
    "📅 Another day":
        "📅 બીજી કોઈ તારીખ",
    "Which day can't you come?\nToday is <b>{today}</b>. Tomorrow is <b>{tomorrow}</b>.":
        "કયા દિવસે નહીં આવી શકો?\nઆજે <b>{today}</b>. આવતી કાલે <b>{tomorrow}</b>.",
    "Whole day":
        "આખો દિવસ",
    "☀️ Morning (AM)":
        "☀️ સવાર (AM)",
    "🌙 Afternoon (PM)":
        "🌙 બપોર (PM)",
    "Which part of the day?":
        "ક્યારે નહીં અવાય? આખો દિવસ, સવારે કે બપોરે?",
    "Please tap one of the buttons above. For another day, tap <b>📅 Another day</b>.":
        "ઉપરનું કોઈ એક બટન દબાવો. બીજી તારીખ માટે <b>📅 બીજી કોઈ તારીખ</b> દબાવો.",
    "Which day can you come after all? Tap a date:":
        "હવે કયા દિવસે આવી શકશો? તારીખ દબાવો:",
    "Which day will you be away? Tap a date:":
        "કયા દિવસે નહીં આવો? તારીખ દબાવો:",
    "What's the first day you can come after all? Tap a date:":
        "હવે કયા દિવસથી આવી શકશો? તારીખ દબાવો:",
    "<b>Tap the day</b> you'll be away.\n(For several days, tap the <b>first</b> day.)":
        "જે દિવસે નહીં આવો <b>તે તારીખ દબાવો</b>.\n(એકથી વધારે દિવસ હોય તો <b>પહેલો</b> દિવસ દબાવો.)",
    "And the last day? (on or after {day}) Tap a date:":
        "અને છેલ્લો દિવસ? ({day} કે તે પછી) તારીખ દબાવો:",
    "And the last day? Tap a date:":
        "અને છેલ્લો દિવસ? તારીખ દબાવો:",
    "✅ Same as before: {choice}":
        "✅ પહેલાં જેવું જ: {choice}",
    "I can come later that day":
        "તે દિવસે મોડેથી આવીશ",
    "From what time can you come? (e.g. 6pm)":
        "કેટલા વાગ્યાથી આવી શકશો? (દા.ત. 6pm)",
    "Sick":
        "બીમાર",
    "Family":
        "કુટુંબનું કામ",
    "Car trouble":
        "ગાડીની તકલીફ",
    "🤒 Sick":
        "🤒 બીમાર",
    "👪 Family":
        "👪 કુટુંબ",
    "🚗 Car":
        "🚗 ગાડી",
    "Skip":
        "રહેવા દો",
    "Why? <b>Type</b> a few words, or tap a button.":
        "કારણ જણાવશો? થોડા શબ્દોમાં <b>લખો</b>, અથવા બટન દબાવો.",
    "Full day":
        "આખો દિવસ",
    "AM only":
        "ફક્ત સવાર (AM)",
    "PM only":
        "ફક્ત બપોર (PM)",
    "{name} · {side}":
        "{name} · {side}",
    "<b>Cancelling your absence</b>":
        "<b>રજા રદ કરવી</b>",
    "You'll be marked available again for that day.":
        "એ દિવસે તમે ફરી શેડ્યૂલમાં આવશો.",
    "You'll be marked available again for those days.":
        "એ દિવસોમાં તમે ફરી શેડ્યૂલમાં આવશો.",
    "Available from {time}":
        "{time} થી આવીશ",
    "{day} · {part}":
        "{day} · {part}",
    "📝 {reason}":
        "📝 {reason}",
    "Mode: Direct submit":
        "રીત: સીધું મોકલવું",
    "<b>Reporting an absence</b>":
        "<b>રજાની જાણ</b>",
    "Submit":
        "Submit",
    "Start over":
        "ફરીથી શરૂ કરો",
    "👉 Open form and press Submit":
        "👉 ફોર્મ ખોલો, Submit દબાવો",
    "⚠️ <b>Not sent yet.</b> Tap 👉 below, then press <b>Submit</b> on the form.":
        "⚠️ <b>હજી મોકલાયું નથી.</b> નીચે 👉 દબાવો, પછી ફોર્મમાં <b>Submit</b> દબાવો.",
    "<b>Step 1 of 2:</b> cancelling your absence":
        "<b>પગલું 1 (કુલ 2):</b> જૂની રજા રદ કરવી",
    "Then tap <b>{button}</b>.":
        "પછી <b>{button}</b> બટન દબાવો.",
    "You'll be back on the schedule for {when}.":
        "તમે ફરી શેડ્યૂલમાં આવશો: {when}.",
    "You stay marked off until {day}.":
        "{day} સુધી તમારી રજા ચાલુ રહેશે.",
    "{when} · {reason}":
        "{when} · {reason}",
    "<b>Marking you off again</b>":
        "<b>રજા ફરીથી નોંધવી</b>",
    "<i>After Submit, tap Back to Telegram on the thank-you page to get a receipt.</i>":
        "<i>Submit દબાવ્યા પછી, આભારના પાના પર Back to Telegram દબાવો એટલે પહોંચ મળશે.</i>",
    "Morning (AM)":
        "સવાર (AM)",
    "Afternoon (PM)":
        "બપોર (PM)",
    "[button] Morning (AM)":
        "સવાર",
    "[button] Afternoon (PM)":
        "બપોર",
    "[button] Whole day":
        "આખો દિવસ",
    "From {time}":
        "{time} થી",
    "Thank you. I will message you here when you are back on the schedule for {when}.":
        "આભાર. તમે ફરી શેડ્યૂલમાં આવો એટલે હું અહીં મેસેજ કરીશ: {when}.",
    "Thank you. I will message you here when you are marked off for {when}.":
        "આભાર. તમારી રજા નોંધાય એટલે હું અહીં મેસેજ કરીશ: {when}.",
    "✅ You're back on the schedule for {when}. See you then!":
        "✅ તમે ફરી શેડ્યૂલમાં છો: {when}. ત્યારે મળીશું!",
    "📌 Saved. You'll be put back on the schedule for {when} when the schedule is ready.":
        "📌 સાચવી લીધું છે: {when}. શેડ્યૂલ બનશે ત્યારે તમે ફરી શેડ્યૂલમાં આવશો.",
    "👀 Received: you can come {when}. A coordinator will check it. Nothing more to do.":
        "👀 જાણ મળી ગઈ કે તમે આવશો: {when}. કો-ઓર્ડિનેટર તે જોઈ લેશે. તમારે હવે કશું કરવાનું નથી.",
    "✅ You're marked off for {when}. Thank you for letting us know.":
        "✅ તમારી રજા નોંધાઈ ગઈ: {when}. જાણ કરવા બદલ આભાર.",
    "📌 Saved for {when}. You'll be marked off when the schedule is ready.":
        "📌 સાચવી લીધું છે: {when}. શેડ્યૂલ બનશે ત્યારે તમારી રજા નોંધાઈ જશે.",
    "👀 Received for {when}. A coordinator will check it. Nothing more to do.":
        "👀 તમારી જાણ મળી ગઈ: {when}. કો-ઓર્ડિનેટર તે જોઈ લેશે. તમારે હવે કશું કરવાનું નથી.",
    "↩️ I can come · {when}":
        "↩️ આવીશ {when}",
    "❌ {name} cancelled the swap. Your shift {shift} is unchanged if you have not sent your form; if you already did, tap ↩️ I can come after all.":
        "❌ {name} તરફથી અદલાબદલી રદ થઈ. તમે ફોર્મ ન મોકલ્યું હોય તો તમારી શિફ્ટ ({shift}) એ જ રહેશે. મોકલી દીધું હોય તો ‘↩️ હવે હું આવીશ’ દબાવો.",
    "the other volunteer":
        "બીજા સ્વયંસેવક",
    "<i>(You changed it on the form. You first picked {when}.)</i>":
        "<i>(તમે ફોર્મમાં ફેરફાર કર્યો છે. પહેલાં તમારી પસંદગી હતી: {when}.)</i>",
    "🔁 Instead: {shift}. A coordinator will confirm your new shift.":
        "🔁 એને બદલે: {shift}. કો-ઓર્ડિનેટર તમારી નવી શિફ્ટ પાકી કરશે.",
    "📧 A copy is on its way to {email}.":
        "📧 એક નકલ {email} પર મોકલી છે.",
    "You already sent this one. Nothing changed.":
        "આ તમે પહેલાં મોકલી દીધું છે. કશો ફેરફાર થયો નથી.",
    "Show more ›":
        "વધારે બતાવો ›",
    "…and {count} more":
        "…અને બીજી {count}",
    "⚠️ <b>New dates not reported yet.</b>":
        "⚠️ <b>નવી તારીખ જણાવવાની હજી બાકી છે.</b>",
    "❌ No new dates":
        "❌ નવી તારીખ નથી",
    "You have no upcoming absences.":
        "આવનારા દિવસોમાં તમારી કોઈ રજા નથી.",
    "<i>Cancelled recently: {list}</i>":
        "<i>હમણાં રદ કરેલી રજા: {list}</i>",
    "<i>Only shows what you reported through this bot.</i>":
        "<i>અહીંથી જણાવેલી રજાઓ જ અહીં દેખાય છે.</i>",
    "That absence is already cancelled.":
        "એ રજા પહેલેથી રદ થઈ ગઈ છે.",
    "A swap can't be changed. You can cancel it here, then start a new one with 🔁 Swap my shift.":
        "અદલાબદલીમાં ફેરફાર થઈ શકતો નથી. અહીં એને રદ કરો, પછી ‘🔁 શિફ્ટની અદલાબદલી’ દબાવીને નવી કરો.",
    "You are only marked off until {day}.":
        "તમારી રજા {day} સુધી જ છે.",
    "Today · {day}":
        "આજે · {day}",
    "Tomorrow · {day}":
        "કાલે · {day}",
    "All of it":
        "બધા દિવસ આવીશ",
    "Your absence: <b>{dates}</b>.\nFrom which day can you come?":
        "તમારી રજા: <b>{dates}</b>.\nકયા દિવસથી આવી શકશો?",
    "Almost done -- one last step! Tap the link below, glance over the pre-filled form, and hit <b>Submit</b> in the form. It's not sent until you do.\n\n<a href=\"{link}\">Open the pre-filled form</a>":
        "બસ, એક છેલ્લું પગલું! નીચેની લિંક દબાવો, ભરેલું ફોર્મ જોઈ લો, અને ફોર્મમાં <b>Submit</b> દબાવો. ત્યાં સુધી કશું મોકલાશે નહીં.\n\n<a href=\"{link}\">ભરેલું ફોર્મ ખોલો</a>",
    "Direct-submit mode isn't turned on yet -- switching you back to the prefilled-link mode for this one.":
        "સીધું મોકલવાની રીત હજી ચાલુ નથી, એટલે આ વખતે ફોર્મની લિંક આપું છું.",
    "✅ Submitted directly -- you're all set.":
        "✅ સીધું મોકલાઈ ગયું. કામ થઈ ગયું.",
    "That didn't go through. Sending you the prefilled link instead so nothing gets lost:":
        "એ મોકલાયું નહીં. કશું રહી ન જાય એટલે ફોર્મની લિંક આપું છું:",
    "That day has passed.":
        "એ દિવસ વીતી ગયો છે.",
    "Please use the newest message.":
        "છેલ્લા મેસેજનાં બટન દબાવો.",
    "Please <b>tap one of the buttons</b> above.":
        "ઉપરનું <b>કોઈ એક બટન દબાવો</b>.",
    "Please <b>tap a date</b> on the calendar above.":
        "ઉપરના કેલેન્ડરમાં <b>તારીખ દબાવો</b>.",
    "Type the reason in a few words, or tap Skip.":
        "કારણ થોડા શબ્દોમાં લખો, અથવા ‘રહેવા દો’ દબાવો.",
    "Day picked: <b>{day}</b>":
        "પસંદ કરેલો દિવસ: <b>{day}</b>",
    "First day: <b>{day}</b>\nNow tap your last day:":
        "પહેલો દિવસ: <b>{day}</b>\nહવે છેલ્લો દિવસ દબાવો:",
    "The last day must be {day} or later.":
        "છેલ્લો દિવસ {day} કે તે પછીનો હોવો જોઈએ.",
    "Days picked: <b>{dates}</b>":
        "પસંદ કરેલા દિવસ: <b>{dates}</b>",
    "Day picked: <b>{day}</b>\nJust this day, or until a later day?":
        "પસંદ કરેલો દિવસ: <b>{day}</b>\nફક્ત આ એક દિવસ, કે પછીની તારીખ સુધી?",
    "Just {day}":
        "ફક્ત {day}",
    "Until a later day":
        "પછીની તારીખ સુધી",
    "You have no absences to cancel.":
        "રદ કરવા માટે કોઈ રજા નથી.",
    "…and {count} more: tap {button}":
        "…અને બીજી {count}: ‘{button}’ દબાવો",
    "Which day can you come after all?":
        "હવે કયા દિવસે આવી શકશો?",
    "Nothing was sent.":
        "કશું મોકલાયું નથી.",
    "⚠️ <b>Not sent yet.</b> Tap 👉 below, then press <b>Submit</b> on the form.\nAlready pressed Submit? Then you're done. I'll message you here in a minute.":
        "⚠️ <b>હજી મોકલાયું નથી.</b> નીચે 👉 દબાવો, પછી ફોર્મમાં <b>Submit</b> દબાવો.\nSubmit દબાવી દીધું છે? તો કામ થઈ ગયું. હું થોડી વારમાં અહીં મેસેજ કરીશ.",
    "⚠️ <b>Not sent yet.</b> Tap 👉 above, then press <b>Submit</b> on the form.\nAlready pressed Submit? Then you're done. I'll message you here in a minute.":
        "⚠️ <b>હજી મોકલાયું નથી.</b> ઉપર 👉 દબાવો, પછી ફોર્મમાં <b>Submit</b> દબાવો.\nSubmit દબાવી દીધું છે? તો કામ થઈ ગયું. હું થોડી વારમાં અહીં મેસેજ કરીશ.",
    "First day: <b>{day}</b>\nNow tap the <b>last</b> day:":
        "પહેલો દિવસ: <b>{day}</b>\nહવે <b>છેલ્લો</b> દિવસ દબાવો:",
    "Tap the first day you <b>can come</b>:":
        "જે દિવસથી <b>આવી શકશો</b> તે તારીખ દબાવો:",
    "OK. Nothing was sent and nothing has changed for {when}.":
        "ભલે. કશું મોકલાયું નથી અને કશો ફેરફાર થયો નથી: {when}",
    "Please tap a date on the calendar.":
        "કેલેન્ડરમાં તારીખ દબાવો.",
    "That is too far ahead. Please tap a date on the calendar.":
        "એ તારીખ બહુ દૂરની છે. કેલેન્ડરમાં તારીખ દબાવો.",
    "You can come from: <b>{day}</b>":
        "આ દિવસથી આવશો: <b>{day}</b>",
    "OK. No new dates.":
        "ભલે. નવી તારીખ નથી.",
    "You are already reporting your new dates.":
        "નવી તારીખ જણાવવાનું ચાલુ જ છે.",
    "Nothing was sent unless you pressed Submit on the form.":
        "ફોર્મમાં Submit દબાવ્યું ન હોય તો કશું મોકલાયું નથી.",
    "That was a while ago. Let's start again.":
        "ઘણી વાર થઈ ગઈ. ચાલો, ફરીથી શરૂ કરીએ.",
    "That calendar is old. Let's start again.":
        "એ કેલેન્ડર જૂનું છે. ચાલો, ફરીથી શરૂ કરીએ.",
    "I didn't understand that. Please tap what you need:":
        "મને સમજાયું નહીં. તમારે જે કરવું હોય તે બટન દબાવો:",
    "Tap it on the calendar, or type it like: <b>Dec 26</b>":
        "કેલેન્ડરમાં તારીખ દબાવો, અથવા આ રીતે લખો: <b>26 ડિસે</b>",
    "I didn't understand that date. Tap it on the calendar, or type it like: <b>Dec 26</b>":
        "એ તારીખ મને સમજાઈ નહીં. કેલેન્ડરમાં તારીખ દબાવો, અથવા આ રીતે લખો: <b>26 ડિસે</b>",
    "❌ Forget it":
        "❌ નથી મોકલવું",
    "📅 Report the new dates":
        "📅 નવી તારીખ જણાવો",
    "<b>Step 2 of 2:</b> report your new dates.":
        "<b>પગલું 2 (કુલ 2):</b> નવી તારીખ જણાવો.",
    "Days that have passed stay as they were.":
        "વીતી ગયેલા દિવસો જેમ છે તેમ રહેશે.",
    "{from_day} – {to_day}":
        "{from_day} – {to_day}",
    "[button] {day} · {part}":
        "{day} {part}",
    "[button] From {time}":
        "{time} થી",
    "✅ {when}: you're back on the schedule":
        "✅ {when}: તમે ફરી શેડ્યૂલમાં છો",
    "🟡 {when}: you said you can come. A coordinator is checking":
        "🟡 {when}: તમે આવશો એમ જણાવ્યું છે. કો-ઓર્ડિનેટર જોઈ રહ્યા છે",
    "🟡 {when}: you said you can come. Saved until the schedule is ready":
        "🟡 {when}: તમે આવશો એમ જણાવ્યું છે. શેડ્યૂલ બને ત્યાં સુધી સાચવ્યું છે",
    "🟡 {when}: you said you can come. I'll message you here":
        "🟡 {when}: તમે આવશો એમ જણાવ્યું છે. હું અહીં મેસેજ કરીશ",
    "🟡 {when}: you said you can come from {day}. Saved until the schedule is ready":
        "🟡 {when}: તમે આવશો એમ જણાવ્યું છે ({day} થી). શેડ્યૂલ બને ત્યાં સુધી સાચવ્યું છે",
    "🟡 {when}: you said you can come from {day}. A coordinator is checking":
        "🟡 {when}: તમે આવશો એમ જણાવ્યું છે ({day} થી). કો-ઓર્ડિનેટર જોઈ રહ્યા છે",
    "✅ {when}: you're marked off":
        "✅ {when}: રજા નોંધાઈ ગઈ",
    "🟡 {when}: a coordinator is checking":
        "🟡 {when}: કો-ઓર્ડિનેટર જોઈ રહ્યા છે",
    "🟡 {when}: saved until the schedule is ready":
        "🟡 {when}: શેડ્યૂલ બને ત્યાં સુધી સાચવ્યું છે",
    "🟡 {when}: sent. I'll message you here":
        "🟡 {when}: મોકલાઈ ગયું. હું અહીં મેસેજ કરીશ",
    "You are already marked off for {when}.":
        "આ રજા પહેલેથી નોંધાયેલી છે: {when}.",
    "You already reported {when}. Nothing more to do.":
        "આની જાણ તમે પહેલેથી કરી દીધી છે: {when}. તમારે હવે કશું કરવાનું નથી.",
    "⚠️ <b>Not sent yet:</b> you can come {when}":
        "⚠️ <b>હજી મોકલાયું નથી:</b> તમે આવશો · {when}",
    "⚠️ <b>Not sent yet:</b> {when}":
        "⚠️ <b>હજી મોકલાયું નથી:</b> {when}",
    "👉 Open form and press Submit · {when}":
        "👉 ફોર્મ ખોલો {when}",
    "❌ Forget it · {when}":
        "❌ નથી મોકલવું {when}",
    "⚠️ You are also still marked off for {when}.":
        "⚠️ આ રજા પણ હજી ચાલુ છે: {when}",
    "🤒 Undo: I can't come · {when}":
        "🤒 નહીં અવાય {when}",
    "👤 My details":
        "👤 મારી વિગતો",
    "<i>Test mode: today is treated as {date}.</i>":
        "<i>ટેસ્ટ: આજની તારીખ {date} ગણી છે.</i>",
    "👉 More is waiting in 🗓 My absences.":
        "👉 બાકીનું જોવા 🗓 મારી રજાઓ દબાવો.",
    "What do you need to do?":
        "તમારે શું કરવું છે?",
    "{line} · 🔁 swap for {shift}":
        "{line} · 🔁 એને બદલે: {shift}",
    "Which one?":
        "કઈ તારીખ?",
    "<b>{when}</b>: you can't come. Is that right?":
        "<b>{when}</b>: તમે નહીં આવી શકો. બરાબર છે?",
    "You can come from <b>{when}</b>. Is that right?":
        "<b>{when}</b>: આ દિવસથી તમે આવશો. બરાબર છે?",
    "📅 <b>{when}</b>. Is that right?":
        "📅 <b>{when}</b>. બરાબર છે?",
    "❌ No":
        "❌ ના",
    "Did you mean <b>{day}</b>?":
        "તમે <b>{day}</b> કહેવા માગો છો?",
    "OK. Please tap what you need:":
        "ભલે. તમારે જે કરવું હોય તે બટન દબાવો:",
    "OK. Tap it on the calendar, or type it like: <b>Dec 26</b>":
        "ભલે. કેલેન્ડરમાં તારીખ દબાવો, અથવા આ રીતે લખો: <b>26 ડિસે</b>",
    "Please tap the day on the calendar.":
        "કેલેન્ડરમાં એ દિવસ દબાવો.",
    "Last step: tap 👉 below, then press <b>Submit</b> on the form.":
        "છેલ્લું પગલું: નીચે 👉 દબાવો, પછી ફોર્મમાં <b>Submit</b> દબાવો.",
    "<b>Step 1 of 3.</b> Which day is the shift you <b>can't do</b>? Tap the date:":
        "<b>પગલું 1 (કુલ 3).</b> કયા દિવસની શિફ્ટમાં <b>નહીં અવાય</b>? તારીખ દબાવો:",
    "<b>Step 2 of 3.</b> Which day do you want <b>instead</b>? Tap the date:":
        "<b>પગલું 2 (કુલ 3).</b> <b>એને બદલે</b> કયો દિવસ જોઈએ છે? તારીખ દબાવો:",
    "✅ Approved by {name}.":
        "✅ {name} તરફથી મંજૂરી મળી.",
    "⚠️ <b>Not sent yet.</b>":
        "⚠️ <b>ફોર્મ હજી મોકલાયું નથી.</b>",
    "🤝 {name} said <b>Yes</b>.":
        "🤝 {name} તરફથી <b>હા</b> આવી ગઈ.",
    "{shift} (swap with {name})":
        "{shift} ({name} સાથે અદલાબદલી)",
    "Is your shift on {day} in the <b>morning (AM)</b> or the <b>afternoon (PM)</b>?":
        "{day}: તમારી શિફ્ટ <b>સવારે (AM)</b> છે કે <b>બપોરે (PM)</b>?",
    "On {day}, do you want the <b>morning (AM)</b> or the <b>afternoon (PM)</b>?":
        "{day}: <b>સવાર (AM)</b> જોઈએ છે કે <b>બપોર (PM)</b>?",
    "Shift I can't do: <b>{day}</b>":
        "જે શિફ્ટમાં નહીં અવાય: <b>{day}</b>",
    "That's the same day you can't do. Please pick a different day.":
        "એ તો એ જ દિવસ છે, જે દિવસે તમારાથી નહીં અવાય. બીજો દિવસ પસંદ કરો.",
    "Day I want instead: <b>{day}</b>":
        "એને બદલે જોઈતો દિવસ: <b>{day}</b>",
    "Same day, {part} instead":
        "એ જ દિવસ, {part}",
    "<b>Step 3 of 3.</b>\n🔴 You give up: <b>{give}</b>\n🟢 You take: <b>{take}</b>\n\nIs another volunteer swapping shifts with you?":
        "<b>પગલું 3 (કુલ 3).</b>\n🔴 તમે છોડો છો: <b>{give}</b>\n🟢 તમે લો છો: <b>{take}</b>\n\nબીજા કોઈ સ્વયંસેવક તમારી સાથે શિફ્ટની અદલાબદલી કરે છે?",
    "👥 Yes, I'm swapping with someone":
        "👥 હા, બીજા સ્વયંસેવક સાથે",
    "🙋 No, it's just me":
        "🙋 ના, ફક્ત હું જ",
    "✏️ Change my choices":
        "✏️ પસંદગી બદલો",
    "Please tap ✅ Yes or ❌ No above.":
        "ઉપર ‘✅ હા’ અથવા ‘❌ ના’ દબાવો.",
    "Please tap one of the buttons above.":
        "ઉપરનું કોઈ એક બટન દબાવો.",
    "You already have a swap for {shift}.":
        "આ શિફ્ટ માટે તમારી એક અદલાબદલી પહેલેથી ચાલુ છે: {shift}.",
    "❌ Cancel this swap":
        "❌ આ અદલાબદલી રદ કરો",
    "This swap is already approved. One step left:":
        "આ અદલાબદલી મંજૂર થઈ ગઈ છે. એક પગલું બાકી છે:",
    "This swap is already ready. One step left:":
        "આ અદલાબદલી તૈયાર થઈ ગઈ છે. એક પગલું બાકી છે:",
    "That swap was already sent or cancelled.":
        "એ અદલાબદલી પહેલેથી મોકલાઈ ગઈ છે અથવા રદ થઈ ગઈ છે.",
    "❌ Swap cancelled. Your shift {shift} is unchanged.":
        "❌ અદલાબદલી રદ થઈ. તમારી શિફ્ટ એ જ રહેશે: {shift}",
    "❌ {name} cancelled this swap before sending the form.\nYou are still marked off {shift}. If you can come, tap ↩️ I can come after all.":
        "❌ {name} તરફથી આ અદલાબદલી રદ થઈ. એમણે ફોર્મ મોકલ્યું ન હતું.\nતમારી આ રજા હજી ચાલુ છે: {shift}. આવી શકો તો ‘↩️ હવે હું આવીશ’ દબાવો.",
    "❌ {name} cancelled this swap before sending the form.\nYour shift {shift} is unchanged.":
        "❌ {name} તરફથી આ અદલાબદલી રદ થઈ. એમણે ફોર્મ મોકલ્યું ન હતું.\nતમારી શિફ્ટ એ જ રહેશે: {shift}",
    "🔴 You give up: {shift}":
        "🔴 તમે છોડો છો: {shift}",
    "🟢 You take: {shift}":
        "🟢 તમે લો છો: {shift}",
    "{give} → {take}":
        "{give} → {take}",
    "⚠️ Swap approved. <b>Not sent yet</b>: {swap}":
        "⚠️ અદલાબદલી મંજૂર. <b>ફોર્મ હજી મોકલાયું નથી</b>: {swap}",
    "⚠️ Swap ready. <b>Not sent yet</b>: {swap}":
        "⚠️ અદલાબદલી તૈયાર. <b>ફોર્મ હજી મોકલાયું નથી</b>: {swap}",
    "🟡 Swap waiting for a coordinator: {swap}":
        "🟡 અદલાબદલી · કો-ઓર્ડિનેટરનો જવાબ બાકી: {swap}",
    "{mine} ↔ {theirs}":
        "{mine} ↔ {theirs}",
    "🟡 Swap waiting for the other volunteer: {swap}":
        "🟡 અદલાબદલી · બીજા સ્વયંસેવકનો જવાબ બાકી: {swap}",
    "🟡 Swap with {name} waiting for a coordinator: {swap}":
        "🟡 {name} સાથે અદલાબદલી · કો-ઓર્ડિનેટરનો જવાબ બાકી: {swap}",
    "❌ Cancel this swap · {shift}":
        "❌ રદ કરો {shift}",
    "🟡 <b>Swap sent to the coordinators.</b>":
        "🟡 <b>અદલાબદલીની વિનંતી કો-ઓર્ડિનેટરને મોકલી છે.</b>",
    "I'll message you here when they answer. <b>Nothing has changed yet.</b>":
        "કો-ઓર્ડિનેટરનો જવાબ આવે એટલે હું અહીં મેસેજ કરીશ. <b>હજી કશું બદલાયું નથી.</b>",
    "🤝 {name} said <b>Yes</b> to the swap.":
        "🤝 અદલાબદલી માટે {name} તરફથી <b>હા</b> આવી ગઈ.",
    "⚠️ I couldn't reach the coordinators. <b>Nothing was sent.</b>":
        "⚠️ કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચ્યો નહીં. <b>કશું મોકલાયું નથી.</b>",
    "Please try again in a few minutes.":
        "થોડી મિનિટ પછી ફરી પ્રયત્ન કરો.",
    "🔁 Try again":
        "🔁 ફરી પ્રયત્ન કરો",
    "That swap was already answered or cancelled.":
        "એ અદલાબદલીનો જવાબ અપાઈ ગયો છે અથવા તે રદ થઈ ગઈ છે.",
    "❌ {name} cancelled the swap. Your shift is unchanged.":
        "❌ {name} તરફથી અદલાબદલી રદ થઈ. તમારી શિફ્ટ એ જ રહેશે.",
    "Your swap for {shift} expired because nobody answered in time.":
        "સમયસર જવાબ ન આવ્યો, એટલે તમારી આ અદલાબદલીનો સમય પૂરો થઈ ગયો: {shift}.",
    "❌ {name} did not approve your swap for {shift}. Your shift stays the same.":
        "❌ {name} તરફથી તમારી આ અદલાબદલી મંજૂર થઈ નથી: {shift}. તમારી શિફ્ટ એ જ રહેશે.",
    "Your swap for {shift} expired.":
        "તમારી આ અદલાબદલીનો સમય પૂરો થઈ ગયો: {shift}.",
    "That swap is no longer open.":
        "એ અદલાબદલી હવે ચાલુ નથી.",
    "They":
        "એ સ્વયંસેવક",
    "This volunteer":
        "આ સ્વયંસેવક",
    "{name} already arranged this swap with someone else, so it is no longer open.":
        "{name} ની આ અદલાબદલી બીજા કોઈ સાથે ગોઠવાઈ ગઈ છે, એટલે તે હવે ચાલુ નથી.",
    "This swap was cancelled.":
        "આ અદલાબદલી રદ થઈ ગઈ છે.",
    "{name}'s swap is no longer open: that day has passed.":
        "{name} ની અદલાબદલી હવે ચાલુ નથી: એ દિવસ વીતી ગયો છે.",
    "{name}'s swap is no longer open: nobody answered within 7 days. Please ask {first} to send it again.":
        "{name} ની અદલાબદલી હવે ચાલુ નથી: 7 દિવસમાં જવાબ આવ્યો નહીં. {first} ને ફરીથી મોકલવા કહો.",
    "You already said Yes. Waiting for a coordinator.":
        "તમે હા પાડી ચૂક્યા છો. કો-ઓર્ડિનેટરનો જવાબ બાકી છે.",
    "You already said Yes. ✅ The swap is approved.":
        "તમે હા પાડી ચૂક્યા છો. ✅ અદલાબદલી મંજૂર થઈ ગઈ છે.",
    "✅ This swap is done. Your new shift is confirmed: {shift}.":
        "✅ આ અદલાબદલી થઈ ગઈ. તમારી નવી શિફ્ટ પાકી થઈ ગઈ: {shift}.",
    "You already said Yes. The swap is approved.":
        "તમે હા પાડી ચૂક્યા છો. અદલાબદલી મંજૂર થઈ ગઈ છે.",
    "A coordinator did not approve this swap. Your shift stays the same.":
        "કો-ઓર્ડિનેટરે આ અદલાબદલી મંજૂર કરી નથી. તમારી શિફ્ટ એ જ રહેશે.",
    "📤 Send the question to them":
        "📤 એમને સવાલ મોકલો",
    "Tap the button below and choose the volunteer you're swapping with. They only have to answer <b>Yes</b> or <b>No</b>.":
        "નીચેનું બટન દબાવો અને જેમની સાથે અદલાબદલી કરવી છે તે સ્વયંસેવકને પસંદ કરો. એમણે ફક્ત <b>હા</b> કે <b>ના</b> કહેવાનું છે.",
    "Ask the other volunteer to send this to this bot:\n<code>/trade {code}</code>":
        "બીજા સ્વયંસેવકને કહો કે આ લખાણ અહીં મોકલે:\n<code>/trade {code}</code>",
    "<b>Almost done.</b>":
        "<b>બસ, થોડું જ બાકી છે.</b>",
    "I'll message you when they answer. <b>Nothing changes until then.</b>":
        "એમનો જવાબ આવે એટલે હું તમને મેસેજ કરીશ. <b>ત્યાં સુધી કશું બદલાશે નહીં.</b>",
    "Jai Swaminarayan. {name} asks: can you swap shifts? You take my {give}. I take your {want}. Tap the link and answer Yes or No.":
        "જય સ્વામિનારાયણ. {name} પૂછે છે: શિફ્ટની અદલાબદલી કરશો? તમે મારી શિફ્ટ લો: {give}. હું તમારી શિફ્ટ લઉં: {want}. લિંક દબાવીને હા કે ના જવાબ આપો.",
    "That's your own swap. Send it to the volunteer you're swapping with.":
        "આ તો તમારી પોતાની અદલાબદલી છે. આ લિંક જેમની સાથે અદલાબદલી કરવી છે તે સ્વયંસેવકને મોકલો.",
    "Sorry, this swap can't be done here. {name} is on the {theirs} schedule and you are on the {yours} schedule. The two schedules are separate, so a shift can only be swapped with a volunteer on your own side.\n<b>Nothing has changed for you.</b>":
        "માફ કરજો, આ અદલાબદલી અહીં થઈ શકે તેમ નથી. {name} {theirs} વિભાગના શેડ્યૂલમાં છે અને તમે {yours} વિભાગના શેડ્યૂલમાં છો. બંને શેડ્યૂલ અલગ છે, એટલે શિફ્ટની અદલાબદલી પોતાના વિભાગના સ્વયંસેવક સાથે જ થઈ શકે છે.\n<b>તમારા માટે કશો ફેરફાર થયો નથી.</b>",
    "❌ {name} opened your swap, but {name} is on the {theirs} schedule. A shift can only be swapped with a volunteer on your own side ({yours}).\nYour shift {shift} is unchanged.":
        "❌ {name} સાથે આ અદલાબદલી થઈ શકે તેમ નથી, કારણ કે તેઓ {theirs} વિભાગના શેડ્યૂલમાં છે. શિફ્ટની અદલાબદલી પોતાના ({yours}) વિભાગના સ્વયંસેવક સાથે જ થઈ શકે છે.\nતમારી શિફ્ટ એ જ રહેશે: {shift}",
    "🔁 Ask someone else":
        "🔁 બીજા કોઈને પૂછો",
    "You already said No to this swap.":
        "આ અદલાબદલી માટે તમે ના પાડી ચૂક્યા છો.",
    "<b>{name} asks: can you swap shifts?</b>\n\n🔴 You give up: <b>{give}</b> ({first} takes it)\n🟢 You take: <b>{take}</b> ({first}'s shift)\n\nIs that OK?":
        "<b>{name} પૂછે છે: શિફ્ટની અદલાબદલી કરશો?</b>\n\n🔴 તમે છોડો છો: <b>{give}</b> ({first} લેશે)\n🟢 તમે લો છો: <b>{take}</b> ({first} પાસેથી)\n\nચાલશે?",
    "This swap is already approved and your form was sent. If you can't do it after all, tap ↩️ I can come below, and tell {name}.":
        "આ અદલાબદલી મંજૂર થઈ ગઈ છે અને તમારું ફોર્મ મોકલાઈ ગયું છે. હવે ન ફાવે તેમ હોય તો નીચે ‘↩️ આવીશ’ દબાવો, અને {name} ને જણાવો.",
    "This swap is already approved and your form was sent. If you can't do it after all, please tell {name} and a coordinator.":
        "આ અદલાબદલી મંજૂર થઈ ગઈ છે અને તમારું ફોર્મ મોકલાઈ ગયું છે. હવે ન ફાવે તેમ હોય તો {name} ને અને કો-ઓર્ડિનેટરને જણાવો.",
    "❌ {name} cancelled the swap. Your shift {shift} is unchanged.":
        "❌ {name} તરફથી અદલાબદલી રદ થઈ. તમારી શિફ્ટ એ જ રહેશે: {shift}",
    "{name} already has a swap for that shift, so this one is no longer open.":
        "એ શિફ્ટ માટે {name} ની બીજી અદલાબદલી ચાલુ છે, એટલે આ હવે ચાલુ નથી.",
    "⚠️ I couldn't reach the coordinators. <b>Nothing was sent.</b> Please tap Yes again in a few minutes.":
        "⚠️ કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચ્યો નહીં. <b>કશું મોકલાયું નથી.</b> થોડી મિનિટ પછી ફરીથી હા દબાવો.",
    "⚠️ {name} said Yes to your swap, but I couldn't reach the coordinators. <b>Nothing was sent.</b> They will tap Yes again in a few minutes.":
        "⚠️ તમારી અદલાબદલી માટે {name} તરફથી હા આવી, પણ કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચ્યો નહીં. <b>કશું મોકલાયું નથી.</b> તેઓ થોડી મિનિટ પછી ફરીથી હા દબાવશે.",
    "OK, no swap. Nothing was changed.":
        "ભલે, અદલાબદલી નહીં થાય. કશો ફેરફાર થયો નથી.",
    "❌ {name} can't swap for {shift}. Your shift is unchanged.":
        "❌ {shift}: અદલાબદલી માટે {name} તરફથી ના આવી. તમારી શિફ્ટ એ જ રહેશે.",
    "<b>Undoing your cancel:</b> this puts your swap back.":
        "<b>અદલાબદલી ફરીથી ચાલુ કરવી:</b> આનાથી તમારી રદ કરેલી અદલાબદલી પાછી આવશે.",
    "🔁 {give} → {take}":
        "🔁 {give} → {take}",
    "Morning":
        "સવાર",
    "Afternoon":
        "બપોર",
    "{day} {part}":
        "{day} {part}",
    "✅ Your new shift is confirmed: <b>{shift}</b>. See you then!":
        "✅ તમારી નવી શિફ્ટ પાકી થઈ ગઈ: <b>{shift}</b>. ત્યારે મળીશું!",
    "↩️ Sorry, that was tapped by mistake. Your swap is waiting for a coordinator again.":
        "↩️ માફ કરજો, કો-ઓર્ડિનેટરથી ભૂલથી બટન દબાઈ ગયું હતું. તમારી અદલાબદલી માટે ફરી એમનો જવાબ બાકી છે.",
    "Please do not send the form yet.":
        "હમણાં ફોર્મ મોકલશો નહીં.",
    "OK, your swap is kept. Nothing was changed.":
        "ભલે, તમારી અદલાબદલી ચાલુ રહેશે. કશો ફેરફાર થયો નથી.",
    "<b>Cancel this swap?</b>":
        "<b>આ અદલાબદલી રદ કરવી છે?</b>",
    "❌ Yes, cancel it":
        "❌ હા, રદ કરો",
    "No, keep it":
        "ના, ચાલુ રાખો",
    "{name} has sent their form. Yours is still waiting. 👉":
        "{name} નું ફોર્મ મોકલાઈ ગયું છે. તમારું હજી બાકી છે. 👉",
    "Thanks, {first}. And your <b>last name</b>?":
        "આભાર, {first}. અને તમારી <b>અટક</b>?",
    "Please tap ✅ Yes or ✏️ No.":
        "‘✅ હા’ અથવા ‘✏️ ના’ દબાવો.",
    "Please tap one of the two buttons.":
        "બેમાંથી એક બટન દબાવો.",
    "Please share your own number with the button below.":
        "નીચેના બટનથી તમારો પોતાનો નંબર મોકલો.",
    "Only the coordinators' group can answer this.":
        "આનો જવાબ ફક્ત કો-ઓર્ડિનેટર આપી શકે છે.",
    "You're all set, {first}. 🙏":
        "{first}, તમારી નોંધણી થઈ ગઈ. 🙏",
    "Your details are updated. 🙏":
        "તમારી વિગતોમાં ફેરફાર થઈ ગયો. 🙏",
    "📅 Coming on <b>{day}</b>":
        "📅 આવીશ: <b>{day}</b>",
    "📅 Away on <b>{day}</b>":
        "📅 રજા: <b>{day}</b>",
    "📅 Coming <b>{dates}</b>":
        "📅 આવીશ: <b>{dates}</b>",
    "📅 Away <b>{dates}</b>":
        "📅 રજા: <b>{dates}</b>",
    "{question}\nYou chose: <b>{choice}</b>":
        "{question}\nતમારી પસંદગી: <b>{choice}</b>",
    "[button] {wd}, {mon} {day}, {year}":
        "{day} {mon} {year}",
    "[button] {wd}, {mon} {day}":
        "{day} {mon}",
    "{wd}, {mon} {day}, {year}":
        "{wd}, {day} {mon} {year}",
    "{wd}, {mon} {day}":
        "{wd}, {day} {mon}",
    "{month} {year}":
        "{month} {year}",
}
# --- END GENERATED ---
