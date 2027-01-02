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
CAN_COME_WORDS = ["હવે આવીશ", "હું આવીશ", "આવીશ", "હવે આવી શકીશ", "આવી શકીશ", "હવે અવાશે", "હવે ફાવશે", "આવી જઈશ",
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
    "Type your <b>full name</b>, like: <i>Asha Patel</i>":
        "તમારું <b>આખું નામ</b> English અક્ષરોમાં લખો, દા.ત. <i>Asha Patel</i>",
    "Please type your <b>full name</b> (first and last) in one message.\nExample: <i>Asha Patel</i>":
        "તમારું <b>આખું નામ</b> (નામ અને અટક) એક જ મેસેજમાં લખો.\nદા.ત. <i>Asha Patel</i>",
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
    "Menu":
        "મેનુ",
    "Start / show the menu":
        "શરૂ કરો / મેનુ બતાવો",
    "Language / ભાષા":
        "ભાષા / Language",
    "What is waiting for a coordinator":
        "What is waiting for a coordinator",
    "🏠 Menu":
        "🏠 મેનુ",
    "Please type it in English letters.":
        "English અક્ષરોમાં લખો.",
    "Please type it in English letters, as on the schedule.":
        "શેડ્યૂલમાં છે તેમ, English અક્ષરોમાં લખો.",
    "🔴 You give up: {shift}":
        "🔴 તમે છોડો છો: {shift}",
    "🟢 You take: {shift}":
        "🟢 તમે લો છો: {shift}",
    "👉 Tap <b>✅ Finish</b>.":
        "👉 <b>✅ પૂરું કરો</b> દબાવો.",
    "OK.":
        "ભલે.",
    "📱 Share my phone number":
        "📱 મારો ફોન નંબર મોકલો",
    "{from_day} to {to_day}":
        "{from_day} થી {to_day}",
    "{from_day} – {to_day}":
        "{from_day} – {to_day}",
    "📅 Another day":
        "📅 બીજી કોઈ તારીખ",
    "Jai Swaminarayan! 🙏\nTap the button below to share your phone number, or type your 10-digit number.":
        "જય સ્વામિનારાયણ 🙏\nતમારો ફોન નંબર આપવા નીચેનું બટન દબાવો, અથવા તમારો 10 આંકડાનો નંબર લખો.",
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
    "Tap the button below to share your phone number.":
        "તમારો ફોન નંબર આપવા નીચેનું બટન દબાવો.",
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
    "You wrote that on {day}, but it reached me only now. Which day do you mean?":
        "એ મેસેજ તમે {day} એ લખ્યો હતો, પણ મને છેક અત્યારે મળ્યો. તમે કયા દિવસની વાત કરો છો?",
    "I don't know that command.":
        "એ કમાન્ડ મને ખબર નથી.",
    "Please use the buttons, or type your answer.":
        "બટન દબાવો, અથવા તમારો જવાબ લખો.",
    "Sorry, I can't read photos, voice messages or stickers.":
        "માફ કરજો, ફોટા, વોઇસ મેસેજ કે સ્ટિકર હું વાંચી શકતો નથી.",
    "👇 Please tap a day.":
        "👇 નીચેનો કોઈ એક દિવસ દબાવો.",
    "👇 Please tap a button.":
        "👇 નીચેનું કોઈ એક બટન દબાવો.",
    "Please answer the newest message, or tap 🏠 Menu.":
        "છેલ્લા મેસેજનો જવાબ આપો, અથવા 🏠 મેનુ દબાવો.",
    "🤒 Can't come today or tomorrow":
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
    "📌 <b>Is the bot not answering?</b>\nUse this form instead. To swap a shift, call a coordinator.":
        "📌 <b>બોટ જવાબ નથી આપતું?</b>\nતો આ ફોર્મ ભરો. શિફ્ટની અદલાબદલી માટે કો-ઓર્ડિનેટરને ફોન કરો.",
    "📝 Open the form":
        "📝 ફોર્મ ખોલો",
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
    "Today · {day}":
        "આજે · {day}",
    "Tomorrow · {day}":
        "કાલે · {day}",
    "<b>Which day can't you come?</b>":
        "<b>કયા દિવસે નહીં અવાય?</b>",
    "Today":
        "આજે",
    "Tomorrow":
        "કાલે",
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
    "📅 More than one day":
        "📅 એકથી વધારે દિવસ",
    "⚠️ You already said you can't come: {when}.":
        "⚠️ તમે પહેલેથી જણાવ્યું છે કે નહીં અવાય: {when}.",
    "<b>Which part of the day?</b>":
        "<b>ક્યારે નહીં અવાય?</b>",
    "🕕 I'll come later that day":
        "🕕 તે દિવસે મોડેથી આવીશ",
    "I can come later that day":
        "તે દિવસે મોડેથી આવીશ",
    "<b>What time will you come?</b>\nTap the closest time, or type it, like 2:30.":
        "<b>કેટલા વાગ્યે આવશો?</b>\nસૌથી નજીકનો સમય દબાવો, અથવા લખો, જેમ કે 2:30.",
    "<b>What time will you come?</b>\nType it, like 6pm.":
        "<b>કેટલા વાગ્યે આવશો?</b>\nઅહીં લખો, દા.ત. 6pm.",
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
    "✅ Confirm":
        "✅ હા, બરાબર છે",
    "<b>Step 1 of 2:</b> cancelling your absence":
        "<b>પગલું 1 (કુલ 2):</b> જૂની રજા રદ કરવી",
    "🤒 Can't come":
        "🤒 નહીં અવાય",
    "<b>Is this right?</b>":
        "<b>આ બરાબર છે?</b>",
    "👉 Tap <b>✅ Confirm</b>, then <b>Submit</b>.":
        "👉 <b>✅ હા, બરાબર છે</b> દબાવો, પછી <b>Submit</b> દબાવો.",
    "<i>After Submit, tap Back to Telegram on the thank-you page, then tap START at the bottom of the chat.</i>":
        "<i>Submit દબાવ્યા પછી, આભારના પાના પર Back to Telegram દબાવો, પછી સૌથી નીચે START દબાવો.</i>",
    "👉 Open form and press Submit":
        "👉 ફોર્મ ખોલો, Submit દબાવો",
    "<i>Your reason was long, so I shortened it on the form.</i>":
        "<i>તમારું કારણ લાંબું હતું, એટલે ફોર્મમાં મેં એને ટૂંકું કર્યું છે.</i>",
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
    "{title} · For: <b>{name}</b>":
        "{title} · કોના માટે: <b>{name}</b>",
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
    "Thank you. I'll message you here when the form for {when} reaches me (usually a minute).":
        "આભાર. ફોર્મ મારા સુધી પહોંચે એટલે હું અહીં મેસેજ કરીશ (મોટે ભાગે એકાદ મિનિટમાં): {when}",
    "✅ <b>Got it.</b> You can come: {when}.":
        "✅ <b>નોંધ લીધી.</b> તમે આવશો: {when}.",
    "✅ <b>Got it.</b> You can't come: {when}.":
        "✅ <b>નોંધ લીધી.</b> તમારાથી નહીં અવાય: {when}.",
    "👀 The form arrived: you can come {when}. The schedule was changed, but a coordinator still has to check it. You don't need to do anything more.":
        "👀 ફોર્મ મળી ગયું કે તમે આવશો: {when}. શેડ્યૂલમાં ફેરફાર થઈ ગયો છે, પણ કો-ઓર્ડિનેટરે એ જોઈ લેવાનું બાકી છે. તમારે હવે કશું કરવાનું નથી.",
    "👀 The schedule was changed for {when}, but a coordinator still has to check it. You don't need to do anything more.":
        "👀 શેડ્યૂલમાં ફેરફાર થઈ ગયો છે: {when}. પણ કો-ઓર્ડિનેટરે એ જોઈ લેવાનું બાકી છે. તમારે હવે કશું કરવાનું નથી.",
    "✅ You're back on the schedule for {when}. See you then!":
        "✅ તમે ફરી શેડ્યૂલમાં છો: {when}. ત્યારે મળીશું!",
    "📌 Saved: you can come {when}. That month's schedule isn't made yet, so nothing is changed yet. It will be applied when the schedule is ready.":
        "📌 સાચવી લીધું છે કે તમે આવશો: {when}. એ મહિનાનું શેડ્યૂલ હજી બન્યું નથી, એટલે હજી કશો ફેરફાર થયો નથી. શેડ્યૂલ બનશે ત્યારે એ લાગુ થશે.",
    "👀 The form arrived: you can come {when}. But the schedule was <b>NOT changed automatically</b>. A coordinator has to do it by hand. You don't need to do anything more.":
        "👀 ફોર્મ મળી ગયું કે તમે આવશો: {when}. પણ શેડ્યૂલમાં <b>આપોઆપ ફેરફાર થયો નથી</b>. કો-ઓર્ડિનેટરે એ જાતે કરવાનું છે. તમારે હવે કશું કરવાનું નથી.",
    "✅ You're marked off for {when}. Thank you for letting us know.":
        "✅ તમારી રજા નોંધાઈ ગઈ: {when}. જાણ કરવા બદલ આભાર.",
    "📌 Saved for {when}. That month's schedule isn't made yet, so nothing is marked. It will be applied when the schedule is ready.":
        "📌 સાચવી લીધું છે: {when}. એ મહિનાનું શેડ્યૂલ હજી બન્યું નથી, એટલે રજા હજી નોંધાઈ નથી. શેડ્યૂલ બનશે ત્યારે એ લાગુ થશે.",
    "👀 The form for {when} arrived, but the schedule was <b>NOT changed automatically</b>. A coordinator has to do it by hand. You don't need to do anything more.":
        "👀 ફોર્મ મળી ગયું: {when}. પણ શેડ્યૂલમાં <b>આપોઆપ ફેરફાર થયો નથી</b>. કો-ઓર્ડિનેટરે એ જાતે કરવાનું છે. તમારે હવે કશું કરવાનું નથી.",
    "↩️ Undo":
        "↩️ પાછું ફેરવો",
    "↩️ I can come · {when}":
        "↩️ આવીશ {when}",
    "the other volunteer":
        "બીજા સ્વયંસેવક",
    "❌ {name} cancelled the swap. Your shift {shift} is unchanged if you have not sent your form; if you already did, tap ↩️ I can come after all.":
        "❌ {name} તરફથી અદલાબદલી રદ થઈ. તમે ફોર્મ ન મોકલ્યું હોય તો તમારી શિફ્ટ ({shift}) એ જ રહેશે. મોકલી દીધું હોય તો ‘↩️ હવે હું આવીશ’ દબાવો.",
    "✅ <b>Got it.</b> You will come later: {when}.":
        "✅ <b>નોંધ લીધી.</b> તમે મોડેથી આવશો: {when}.",
    "✅ <b>Got it.</b> Cancelled: {when}.":
        "✅ <b>નોંધ લીધી.</b> આ રજા રદ થઈ: {when}.",
    "👉 Now tap <b>{button}</b>.":
        "👉 હવે <b>{button}</b> બટન દબાવો.",
    "⚠️ <b>But this swap is not approved any more.</b> If you can come, tap ↩️ I can come after all.":
        "⚠️ <b>પણ આ અદલાબદલી હવે મંજૂર નથી.</b> જો તમે આવી શકો, તો ↩️ દબાવો.",
    "✅ <b>Got it. Your swap is done.</b>":
        "✅ <b>નોંધ લીધી. તમારી અદલાબદલી થઈ ગઈ.</b>",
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
    "<b>Tap one to cancel or change it.</b>":
        "<b>રદ કરવા કે બદલવા માટે તેના પર દબાવો.</b>",
    "You have no upcoming absences.":
        "આવનારા દિવસોમાં તમારી કોઈ રજા નથી.",
    "🔒 Your info is used only for the seva schedule. Details: /privacy":
        "🔒 તમારી માહિતી ફક્ત સેવાના શેડ્યૂલ માટે વપરાય છે. વધુ માહિતી: /privacy",
    "🔒 <b>Your info</b>\n\n<b>What:</b> your name, phone, side, Telegram ID, and the days, swaps and any reason you give. Your email, only if you give it.\n<b>Why:</b> only for the seva schedule.\n<b>Who sees it:</b> the coordinators and the people who run this bot. In a swap, the other volunteer sees your name and shift.\n<b>Where:</b> BAPS Microsoft 365, this bot's server (Railway) and Telegram.\n<b>How long:</b> old requests leave this bot about 2 months after the day; your details after a year without use. Coordinators keep their own records.\n\nPlease don't write medical details.":
        "🔒 <b>તમારી માહિતી</b>\n\n<b>શું:</b> તમારું નામ, ફોન નંબર, વિભાગ, Telegram ID, અને તમે જણાવેલી રજા, અદલાબદલી તથા કારણ (જો આપો તો). ઈમેલ, જો તમે આપો તો જ.\n<b>શા માટે:</b> ફક્ત સેવાના શેડ્યૂલ માટે.\n<b>કોણ જોઈ શકે:</b> કો-ઓર્ડિનેટર અને આ બોટ ચલાવનાર. અદલાબદલીમાં બીજા સ્વયંસેવકને તમારું નામ અને શિફ્ટ દેખાય છે.\n<b>ક્યાં:</b> BAPS Microsoft 365, આ બોટનું સર્વર (Railway) અને Telegram.\n<b>કેટલો સમય:</b> જૂની વિનંતીઓ એ દિવસ પછી લગભગ 2 મહિને આ બોટમાંથી નીકળી જાય છે, અને એક વર્ષ સુધી બોટ ન વાપરો તો તમારી વિગતો પણ. કો-ઓર્ડિનેટર પાસે એમની નોંધ રહે છે.\n\nમહેરબાની કરીને બીમારીની વિગતો ન લખશો.",
    "<b>Delete your info from this bot?</b>\n\nWhat you already reported <b>stays with the coordinators</b>. To change it later, ask a coordinator.\nSafety copies go after about a week. Your name in an old swap goes about 2 months after that day.":
        "<b>આ બોટમાંથી તમારી માહિતી કાઢી નાખવી છે?</b>\n\nતમે અત્યાર સુધી જણાવેલું <b>કો-ઓર્ડિનેટર પાસે રહેશે</b>. પછી ફેરફાર કરવો હોય તો કો-ઓર્ડિનેટરને કહો.\nસાચવેલી નકલો લગભગ એક અઠવાડિયામાં નીકળી જશે. જૂની અદલાબદલીમાં તમારું નામ એ દિવસ પછી લગભગ 2 મહિને નીકળી જશે.",
    "Something is still open: a request, a swap, or a day you offered to help. Cancel it first, or wait until that day is over.":
        "હજી કંઈક બાકી છે: વિનંતી, અદલાબદલી, અથવા મદદ માટે હા પાડેલો દિવસ. પહેલાં એને રદ કરો, અથવા એ દિવસ વીતે ત્યાં સુધી રાહ જુઓ.",
    "✅ <b>Your info is deleted from this bot.</b>\nTo use it again, send /start.\nTo clear this chat too, delete it in Telegram.":
        "✅ <b>આ બોટમાંથી તમારી માહિતી કાઢી નાખી છે.</b>\nફરી વાપરવા માટે /start મોકલો.\nઆ ચેટ પણ કાઢવી હોય તો Telegram માં એને ડિલીટ કરો.",
    "⚠️ <b>Not deleted.</b> Please try again later.":
        "⚠️ <b>માહિતી કાઢી શકાઈ નથી.</b> થોડી વાર પછી ફરી પ્રયત્ન કરો.",
    "🗑 Delete my info":
        "🗑 મારી માહિતી કાઢી નાખો",
    "🗑 Yes, delete":
        "🗑 હા, કાઢી નાખો",
    "🔒 Privacy":
        "🔒 ગોપનીયતા",
    "Your info and privacy":
        "તમારી માહિતી અને ગોપનીયતા",
    "👤 My details":
        "👤 મારી વિગતો",
    "From {day}":
        "{day} થી",
    "…and {count} more":
        "…અને બીજી {count}",
    "⚠️ <b>New dates not reported yet.</b>":
        "⚠️ <b>નવી તારીખ જણાવવાની હજી બાકી છે.</b>",
    "❌ No new dates":
        "❌ નવી તારીખ નથી",
    "Nothing else is waiting.":
        "બીજું કશું બાકી નથી.",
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
    "<b>Cancel all of it?</b>":
        "<b>આખી રજા રદ કરવી છે?</b>",
    "✅ Yes, all of it":
        "✅ હા, આખી રજા",
    "📅 Only from a later day":
        "📅 પછીના દિવસથી આવીશ",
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
    "Please tap one of the buttons above.":
        "ઉપરનું કોઈ એક બટન દબાવો.",
    "That shift is over.":
        "એ શિફ્ટ પૂરી થઈ ગઈ છે.",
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
    "<b>Last day you're away?</b>\nFirst day: {day}":
        "<b>રજાનો છેલ્લો દિવસ કયો?</b>\nપહેલો દિવસ: {day}",
    "First day: <b>{day}</b>\nNow tap the <b>last</b> day:":
        "પહેલો દિવસ: <b>{day}</b>\nહવે <b>છેલ્લો</b> દિવસ દબાવો:",
    "Tap the first day you <b>can come</b>:":
        "જે દિવસથી <b>આવી શકશો</b> તે તારીખ દબાવો:",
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
    "I didn't understand that. Please tap a button.":
        "મને સમજાયું નહીં. નીચેનું કોઈ એક બટન દબાવો.",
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
    "📋 More…":
        "📋 બાકીનું જુઓ",
    "Days that have passed stay as they were.":
        "વીતી ગયેલા દિવસો જેમ છે તેમ રહેશે.",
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
    "🟡 {when}: you said you can come. Waiting for the form":
        "🟡 {when}: તમે આવશો એમ જણાવ્યું છે. ફોર્મની રાહ જોવાય છે",
    "🟡 {when}: you said you can come from {day}. Saved until the schedule is ready":
        "🟡 {when}: તમે આવશો એમ જણાવ્યું છે ({day} થી). શેડ્યૂલ બને ત્યાં સુધી સાચવ્યું છે",
    "🟡 {when}: you said you can come from {day}. A coordinator is checking":
        "🟡 {when}: તમે આવશો એમ જણાવ્યું છે ({day} થી). કો-ઓર્ડિનેટર જોઈ રહ્યા છે",
    "✅ {when}: you're marked off":
        "✅ {when}: રજા નોંધાઈ ગઈ",
    "🟡 {when}: marked on the schedule. A coordinator still has to check it":
        "🟡 {when}: શેડ્યૂલમાં નોંધાઈ ગયું છે. કો-ઓર્ડિનેટરે જોઈ લેવાનું બાકી છે",
    "🟡 {when}: NOT marked off yet. A coordinator has to do it by hand":
        "🟡 {when}: રજા હજી નોંધાઈ નથી. કો-ઓર્ડિનેટરે જાતે નોંધવાની છે",
    "🟡 {when}: saved, NOT marked off yet (that month's schedule isn't made)":
        "🟡 {when}: સાચવ્યું છે, રજા હજી નોંધાઈ નથી (એ મહિનાનું શેડ્યૂલ બન્યું નથી)",
    "🟡 {when}: waiting for the form":
        "🟡 {when}: ફોર્મની રાહ જોવાય છે",
    "⚠️ You already told me: {when}.":
        "⚠️ તમે પહેલેથી જણાવ્યું છે: {when}.",
    "You are already marked off for {when}.":
        "આ રજા પહેલેથી નોંધાયેલી છે: {when}.",
    "You already reported {when}. Nothing more to do.":
        "આની જાણ તમે પહેલેથી કરી દીધી છે: {when}. તમારે હવે કશું કરવાનું નથી.",
    "⚠️ But you will still come later: {when}.":
        "⚠️ પણ આ દિવસે તમે મોડેથી આવશો: {when}.",
    "⚠️ But you still can't come: {when}.":
        "⚠️ પણ આ દિવસે તમારાથી નહીં અવાય: {when}.",
    "🟡 <b>Swap not cancelled yet:</b> {when}":
        "🟡 <b>અદલાબદલી હજી રદ થઈ નથી:</b> {when}",
    "🟡 <b>Not finished:</b> you can come {when}":
        "🟡 <b>હજી અધૂરું છે:</b> તમે આવશો, {when}",
    "🟡 <b>Not finished:</b> {when}":
        "🟡 <b>હજી અધૂરું છે:</b> {when}",
    "🟡 <b>Waiting for the form:</b> you can come {when}":
        "🟡 <b>ફોર્મની રાહ જોવાય છે:</b> તમે આવશો · {when}",
    "🟡 <b>Waiting for the form:</b> {when}":
        "🟡 <b>ફોર્મની રાહ જોવાય છે:</b> {when}",
    "❌ Finish cancelling":
        "❌ રદ કરવાનું પૂરું કરો",
    "🔁 Keep my swap":
        "🔁 અદલાબદલી ચાલુ રાખો",
    "👉 Open form and press Submit · {when}":
        "👉 ફોર્મ ખોલો {when}",
    "❌ Forget it · {when}":
        "❌ નથી મોકલવું {when}",
    "🔁 New swap":
        "🔁 નવી અદલાબદલી",
    "<i>Test mode: today is treated as {date}.</i>":
        "<i>ટેસ્ટ: આજની તારીખ {date} ગણી છે.</i>",
    "<b>What do you need?</b>":
        "<b>તમારે શું કરવું છે?</b>",
    "⚠️ You are also still marked off for {when}.":
        "⚠️ આ રજા પણ હજી ચાલુ છે: {when}",
    "🤒 Undo: I can't come · {when}":
        "🤒 નહીં અવાય {when}",
    "👉 More is waiting in 🗓 My absences.":
        "👉 બાકીનું જોવા 🗓 મારી રજાઓ દબાવો.",
    "👉 More is waiting: tap 📋 More…":
        "👉 બીજું પણ બાકી છે: ‘📋 બાકીનું જુઓ’ દબાવો.",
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
    "Tap 👉 below, then press the <b>Submit</b> button at the very bottom of the form. Nothing changes before that.":
        "નીચે 👉 દબાવો, પછી ફોર્મમાં સૌથી નીચે આવેલું <b>Submit</b> બટન દબાવો. ત્યાં સુધી કશું બદલાશે નહીં.",
    "<b>Step 1 of 3.</b> Which day is the shift you <b>can't do</b>? Tap the date:":
        "<b>પગલું 1 (કુલ 3).</b> કયા દિવસની શિફ્ટમાં <b>નહીં અવાય</b>? તારીખ દબાવો:",
    "✅ Finish":
        "✅ પૂરું કરો",
    "👉 <b>Not sent.</b> Tap below, choose them, press <b>Send</b>.":
        "👉 <b>હજી મોકલાયું નથી.</b> નીચે દબાવો, એમને પસંદ કરો, પછી <b>Send</b> દબાવો.",
    "👉 Tap <b>✅ Finish</b>, then press <b>Submit</b> on the form.":
        "👉 <b>✅ પૂરું કરો</b> દબાવો, પછી ફોર્મમાં <b>Submit</b> દબાવો.",
    "❌ {name} cancelled the swap.\n🔴 Don't come: {given}\nCan you come {shift}?":
        "❌ {name} તરફથી અદલાબદલી રદ થઈ.\n🔴 આ શિફ્ટમાં ન આવશો: {given}\nઆ શિફ્ટમાં આવી શકશો? {shift}",
    "Can you come {shift}?":
        "આ શિફ્ટમાં આવી શકશો? {shift}",
    "🟡 <b>Your swap is not approved yet.</b>":
        "🟡 <b>તમારી અદલાબદલી હજી મંજૂર થઈ નથી.</b>",
    "Please come: {shift}":
        "તમારી શિફ્ટમાં આવજો: {shift}",
    "⏰ <b>Swap not approved yet.</b>":
        "⏰ <b>અદલાબદલી હજી મંજૂર થઈ નથી.</b>",
    "❌ <b>Swap not approved.</b>":
        "❌ <b>અદલાબદલી મંજૂર થઈ નથી.</b>",
    "❌ Swap cancelled.":
        "❌ અદલાબદલી રદ થઈ.",
    "❌ {name} cancelled the swap.":
        "❌ {name} તરફથી અદલાબદલી રદ થઈ.",
    "❌ {name} can't swap.":
        "❌ {name} સાથે અદલાબદલી નહીં થઈ શકે.",
    "🎉 <b>Your swap is on again.</b>":
        "🎉 <b>તમારી અદલાબદલી ફરી ચાલુ છે.</b>",
    "⚠️ <b>Not sent.</b> Please try again.":
        "⚠️ <b>મોકલાયું નથી.</b> ફરી પ્રયત્ન કરો.",
    "🟡 <b>{name}</b> asks to swap shifts with you.":
        "🟡 <b>{name}</b> તમારી સાથે શિફ્ટની અદલાબદલી કરવા માગે છે.",
    "🎉 <b>Your swap is approved.</b>":
        "🎉 <b>તમારી અદલાબદલી મંજૂર થઈ.</b>",
    "I'll message you when it's approved.":
        "મંજૂર થાય એટલે હું તમને મેસેજ કરીશ.",
    "<b>Step 2 of 3.</b> Which day do you want <b>instead</b>? Tap the date:":
        "<b>પગલું 2 (કુલ 3).</b> <b>એને બદલે</b> કયો દિવસ જોઈએ છે? તારીખ દબાવો:",
    "⚠️ <b>Approved by {name}, but NOT done yet:</b> one more step.":
        "⚠️ <b>{name} તરફથી મંજૂરી મળી, પણ કામ હજી પૂરું થયું નથી:</b> એક પગલું બાકી છે.",
    "⚠️ <b>NOT done yet:</b> one more step.":
        "⚠️ <b>કામ હજી પૂરું થયું નથી:</b> એક પગલું બાકી છે.",
    "🤝 {name} said <b>Yes</b>.":
        "🤝 {name} તરફથી <b>હા</b> આવી ગઈ.",
    "⬅️ Back":
        "⬅️ પાછા",
    "{shift} (swap with {name})":
        "{shift} ({name} સાથે અદલાબદલી)",
    "{start} to {end}":
        "{start} થી {end}",
    "Same day, {part} instead":
        "એ જ દિવસ, {part}",
    "<b>Which shift can't you do?</b>":
        "<b>કઈ શિફ્ટમાં નહીં અવાય?</b>",
    "<b>Which day instead?</b>":
        "<b>એના બદલે કયા દિવસે આવશો?</b>",
    "⚠️ <b>You already said you can't come on {day}.</b> Pick another day.":
        "⚠️ <b>તમે પહેલેથી જણાવ્યું છે કે આ દિવસે નહીં અવાય: {day}.</b> બીજો દિવસ પસંદ કરો.",
    "<b>Morning or afternoon?</b>":
        "<b>સવારે કે બપોરે?</b>",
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
    "<b>Are you swapping with someone?</b>":
        "<b>કોઈની સાથે અદલાબદલી કરો છો?</b>",
    "👥 Yes, pick them":
        "👥 હા, પસંદ કરું",
    "✅ Confirm · just me":
        "✅ હા, બરાબર છે · ફક્ત હું",
    "👥 With another volunteer":
        "👥 બીજા સ્વયંસેવક સાથે",
    "I need their <b>phone number</b>, not their name.":
        "મારે તેમનો <b>ફોન નંબર</b> જોઈએ, નામ નહીં.",
    "🙋 No, it's just me":
        "🙋 ના, ફક્ત હું જ",
    "<b>Step 3 of 3.</b>\n🔴 You give up: <b>{give}</b>\n🟢 You take: <b>{take}</b>\n\nIs another volunteer swapping shifts with you?":
        "<b>પગલું 3 (કુલ 3).</b>\n🔴 તમે છોડો છો: <b>{give}</b>\n🟢 તમે લો છો: <b>{take}</b>\n\nબીજા કોઈ સ્વયંસેવક તમારી સાથે શિફ્ટની અદલાબદલી કરે છે?",
    "👥 Yes, swapping with someone":
        "👥 હા, બીજા સ્વયંસેવક સાથે",
    "👥 With: {name}":
        "👥 કોની સાથે: {name}",
    "Please tap ✅ Yes or ❌ No above.":
        "ઉપર ‘✅ હા’ અથવા ‘❌ ના’ દબાવો.",
    "You already asked {name}: {shift}":
        "તમે {name} ને પૂછી ચૂક્યા છો: {shift}",
    "You already asked {name} about {shift}. Wait for their answer, or cancel that swap first.":
        "આ શિફ્ટ માટે તમે {name} ને પૂછી ચૂક્યા છો: {shift}. એમના જવાબની રાહ જુઓ, અથવા પહેલાં એ અદલાબદલી રદ કરો.",
    "You already have a swap for {shift}.":
        "આ શિફ્ટ માટે તમારી એક અદલાબદલી પહેલેથી ચાલુ છે: {shift}.",
    "❌ Cancel this swap":
        "❌ આ અદલાબદલી રદ કરો",
    "✏️ Change this swap":
        "✏️ આ અદલાબદલી બદલો",
    "🙋 No one, it's just me":
        "🙋 કોઈ નહીં, ફક્ત હું જ",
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
    "📤 Send the question to them":
        "📤 એમને સવાલ મોકલો",
    "🟡 Not approved yet: {swap}":
        "🟡 હજી મંજૂર થઈ નથી: {swap}",
    "🎉 Approved: {swap}":
        "🎉 મંજૂર થઈ: {swap}",
    "{give} → {take}":
        "{give} → {take}",
    "🎉 <b>Your swap is approved.</b> One last step: {shift}":
        "🎉 <b>તમારી અદલાબદલી મંજૂર થઈ.</b> એક છેલ્લું પગલું: {shift}",
    "🟡 Swap approved, NOT done yet. <b>Waiting for the form:</b> {swap}":
        "🟡 અદલાબદલી મંજૂર, પણ હજી પૂરી નથી. <b>ફોર્મની રાહ જોવાય છે:</b> {swap}",
    "🟡 Swap NOT done yet. <b>Waiting for the form:</b> {swap}":
        "🟡 અદલાબદલી હજી પૂરી નથી. <b>ફોર્મની રાહ જોવાય છે:</b> {swap}",
    "⚠️ Swap <b>NOT sent yet</b>, I can't reach the coordinators: {swap}":
        "⚠️ અદલાબદલી <b>હજી મોકલાઈ નથી</b>, કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચતો નથી: {swap}",
    "🟡 Swap waiting for a coordinator: {swap}":
        "🟡 અદલાબદલી · કો-ઓર્ડિનેટરનો જવાબ બાકી: {swap}",
    "{mine} ↔ {theirs}":
        "{mine} ↔ {theirs}",
    "🟡 No answer yet: {shift}":
        "🟡 હજી જવાબ આવ્યો નથી: {shift}",
    "🟡 Swap waiting for {name}: {swap}":
        "🟡 અદલાબદલી · {name} નો જવાબ બાકી: {swap}",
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
    "✅ <b>Thank you.</b>":
        "✅ <b>આભાર.</b>",
    "✅ <b>Sent.</b>":
        "✅ <b>મોકલી દીધું.</b>",
    "🤝 {name} said <b>Yes</b> to the swap.":
        "🤝 અદલાબદલી માટે {name} તરફથી <b>હા</b> આવી ગઈ.",
    "⚠️ I couldn't reach the coordinators. <b>Nothing was sent.</b>":
        "⚠️ કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચ્યો નહીં. <b>કશું મોકલાયું નથી.</b>",
    "Please try again in a few minutes.":
        "થોડી મિનિટ પછી ફરી પ્રયત્ન કરો.",
    "🔁 Try again":
        "🔁 ફરી પ્રયત્ન કરો",
    "⚠️ I can't reach the coordinators right now. Your swap is <b>NOT sent</b>.":
        "⚠️ અત્યારે કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચતો નથી. તમારી અદલાબદલી <b>મોકલાઈ નથી</b>.",
    "Please contact a coordinator directly. I will keep trying, and I will message you here when it is sent.":
        "કો-ઓર્ડિનેટરનો સીધો સંપર્ક કરો. હું પ્રયત્ન ચાલુ રાખીશ, અને મોકલાય એટલે અહીં મેસેજ કરીશ.",
    "That swap was already answered or cancelled.":
        "એ અદલાબદલીનો જવાબ અપાઈ ગયો છે અથવા તે રદ થઈ ગઈ છે.",
    "🔁 Ask again":
        "🔁 ફરી પૂછો",
    "❌ {name} cancelled the swap. Your shift is unchanged.":
        "❌ {name} તરફથી અદલાબદલી રદ થઈ. તમારી શિફ્ટ એ જ રહેશે.",
    "Your swap for {shift} expired because nobody answered in time.":
        "સમયસર જવાબ ન આવ્યો, એટલે તમારી આ અદલાબદલીનો સમય પૂરો થઈ ગયો: {shift}.",
    "❌ {name} did not approve your swap for {shift}. Your shift stays the same.":
        "❌ {name} તરફથી તમારી આ અદલાબદલી મંજૂર થઈ નથી: {shift}. તમારી શિફ્ટ એ જ રહેશે.",
    "Your swap for {shift} expired.":
        "તમારી આ અદલાબદલીનો સમય પૂરો થઈ ગયો: {shift}.",
    "Your shift is unchanged.":
        "તમારી શિફ્ટ એ જ રહેશે.",
    "🔁 Ask someone else":
        "🔁 બીજા કોઈને પૂછો",
    "That swap is no longer open.":
        "એ અદલાબદલી હવે ચાલુ નથી.",
    "They":
        "એ સ્વયંસેવક",
    "This volunteer":
        "આ સ્વયંસેવક",
    "{name} already arranged this swap with someone else, so it is no longer open.":
        "{name} ની આ અદલાબદલી બીજા કોઈ સાથે ગોઠવાઈ ગઈ છે, એટલે તે હવે ચાલુ નથી.",
    "You already said No to this swap.":
        "આ અદલાબદલી માટે તમે ના પાડી ચૂક્યા છો.",
    "This swap was cancelled.":
        "આ અદલાબદલી રદ થઈ ગઈ છે.",
    "{name}'s swap is no longer open: that day has passed.":
        "{name} ની અદલાબદલી હવે ચાલુ નથી: એ દિવસ વીતી ગયો છે.",
    "{name}'s swap is no longer open: nobody answered within 7 days. Please ask {first} to send it again.":
        "{name} ની અદલાબદલી હવે ચાલુ નથી: 7 દિવસમાં જવાબ આવ્યો નહીં. {first} ને ફરીથી મોકલવા કહો.",
    "✅ You already said Yes.":
        "✅ તમે પહેલેથી હા કહી છે.",
    "You already said Yes. Waiting for a coordinator.":
        "તમે હા પાડી ચૂક્યા છો. કો-ઓર્ડિનેટરનો જવાબ બાકી છે.",
    "You already said Yes. ⚠️ The swap is approved, but <b>NOT done yet</b>.":
        "તમે હા પાડી ચૂક્યા છો. ⚠️ અદલાબદલી મંજૂર થઈ ગઈ છે, પણ <b>હજી પૂરી થઈ નથી</b>.",
    "✅ This swap is done. Your new shift is confirmed: {shift}.":
        "✅ આ અદલાબદલી થઈ ગઈ. તમારી નવી શિફ્ટ પાકી થઈ ગઈ: {shift}.",
    "You already said Yes. The swap is approved.":
        "તમે હા પાડી ચૂક્યા છો. અદલાબદલી મંજૂર થઈ ગઈ છે.",
    "A coordinator did not approve this swap. Your shift stays the same.":
        "કો-ઓર્ડિનેટરે આ અદલાબદલી મંજૂર કરી નથી. તમારી શિફ્ટ એ જ રહેશે.",
    "You asked <b>{name}</b>. No answer yet. What do you want to do?":
        "તમે <b>{name}</b> ને પૂછ્યું છે. હજી જવાબ આવ્યો નથી. તમારે શું કરવું છે?",
    "Nobody has answered yet. What do you want to do?":
        "હજી કોઈનો જવાબ આવ્યો નથી. તમારે શું કરવું છે?",
    "👥 Swap with someone else":
        "👥 બીજા કોઈની સાથે",
    "⏳ Keep waiting":
        "⏳ જવાબની રાહ જોઈશ",
    "Tap the button below, choose the volunteer you're swapping with, <b>then press Send ➤</b>. Nothing is sent until you press Send. They only have to answer <b>Yes</b> or <b>No</b>.":
        "નીચેનું બટન દબાવો, જેમની સાથે અદલાબદલી કરવી છે તે સ્વયંસેવકને પસંદ કરો, <b>પછી મોકલવાનું બટન ➤ દબાવો</b>. એ બટન દબાવો નહીં ત્યાં સુધી કશું મોકલાશે નહીં. એમણે ફક્ત <b>હા</b> કે <b>ના</b> કહેવાનું છે.",
    "Ask the other volunteer to send this to this bot:\n<code>/trade {code}</code>":
        "બીજા સ્વયંસેવકને કહો કે આ લખાણ અહીં મોકલે:\n<code>/trade {code}</code>",
    "👥 Didn't get it? Choose them":
        "👥 એમને ન મળ્યું? નામ પસંદ કરો",
    "<b>Almost done.</b>":
        "<b>બસ, થોડું જ બાકી છે.</b>",
    "I'll message you when they answer. <b>Nothing changes until then.</b>":
        "એમનો જવાબ આવે એટલે હું તમને મેસેજ કરીશ. <b>ત્યાં સુધી કશું બદલાશે નહીં.</b>",
    "<b>{name} asks: can you swap shifts?</b>\n\n🔴 You give up: <b>{give}</b> ({first} takes it)\n🟢 You take: <b>{take}</b> ({first}'s shift)\n\nIs that OK?":
        "<b>{name} પૂછે છે: શિફ્ટની અદલાબદલી કરશો?</b>\n\n🔴 તમે છોડો છો: <b>{give}</b> ({first} લેશે)\n🟢 તમે લો છો: <b>{take}</b> ({first} પાસેથી)\n\nચાલશે?",
    "<b>{name} asks: can you swap shifts?</b>\n\n🔴 You give up: <b>{give}</b>\n🟢 You take: <b>{take}</b>":
        "<b>{name} પૂછે છે: શિફ્ટની અદલાબદલી કરશો?</b>\n\n🔴 તમે છોડો છો: <b>{give}</b>\n🟢 તમે લો છો: <b>{take}</b>",
    "👥 Choose from my contacts":
        "👥 કોન્ટેક્ટમાંથી પસંદ કરો",
    "👉 Answer":
        "👉 જવાબ આપો",
    "⚠️ That volunteer is {theirs}, you are {yours}. You can only swap with your own side.":
        "⚠️ એ સ્વયંસેવક {theirs} વિભાગમાં છે, તમે {yours} વિભાગમાં. અદલાબદલી પોતાના વિભાગમાં જ થઈ શકે.",
    "Sorry, this swap can't be done here. That volunteer is on the {theirs} schedule and you are on the {yours} schedule. The two schedules are separate, so a shift can only be swapped with a volunteer on your own side.":
        "માફ કરજો, આ અદલાબદલી અહીં થઈ શકે તેમ નથી. એ સ્વયંસેવક {theirs} વિભાગના શેડ્યૂલમાં છે અને તમે {yours} વિભાગના શેડ્યૂલમાં છો. બંને શેડ્યૂલ અલગ છે, એટલે શિફ્ટની અદલાબદલી પોતાના વિભાગના સ્વયંસેવક સાથે જ થઈ શકે છે.",
    "<b>Who are you swapping with?</b>\nTap 👥 below, or type their phone number.":
        "<b>કોની સાથે અદલાબદલી કરવી છે?</b>\nનીચે 👥 દબાવો, અથવા એમનો ફોન નંબર લખો.",
    "<b>Who are you swapping with?</b>\nType their phone number here.":
        "<b>કોની સાથે અદલાબદલી કરવી છે?</b>\nએમનો ફોન નંબર અહીં લખો.",
    "<b>Who are you swapping with?</b>\nTap <b>👥 Choose from my contacts</b> at the bottom of the screen and pick them.\nOr type their phone number here.":
        "<b>કોની સાથે અદલાબદલી કરવી છે?</b>\nસૌથી નીચેનું <b>👥 કોન્ટેક્ટમાંથી પસંદ કરો</b> બટન દબાવો અને એમનું નામ પસંદ કરો.\nઅથવા એમનો ફોન નંબર અહીં લખો.",
    "🔗 Send a link instead":
        "🔗 લિંક મોકલો",
    "Can't find them? Send them a link instead.":
        "એમનું નામ ન મળે તો એમને લિંક મોકલો.",
    "The list can't be opened on this phone. Please type their phone number.":
        "આ ફોનમાં લિસ્ટ ખૂલતું નથી. એમનો ફોન નંબર લખો.",
    "The list of contacts can't be opened on this phone. Type their phone number here, or send them a link instead.":
        "આ ફોનમાં કોન્ટેક્ટનું લિસ્ટ નથી ખૂલતું. એમનો ફોન નંબર અહીં લખો, અથવા એમને લિંક મોકલો.",
    "Please type the full phone number, all 10 digits, like <b>929 555 0100</b>.":
        "10 આંકડાનો આખો ફોન નંબર લખો, દા.ત. <b>929 555 0100</b>.",
    "Tap <b>👥 Choose from my contacts</b> at the bottom of the screen, or type their phone number.":
        "સૌથી નીચેનું <b>👥 કોન્ટેક્ટમાંથી પસંદ કરો</b> બટન દબાવો, અથવા એમનો ફોન નંબર લખો.",
    "That was too many phone numbers. Please use the button.":
        "ઘણા બધા ફોન નંબર લખાઈ ગયા. બટન વાપરો.",
    "That was too many phone numbers. Please try again in an hour, or tap <b>👥 Choose from my contacts</b> at the bottom of the screen.":
        "ઘણા બધા ફોન નંબર લખાઈ ગયા. એક કલાક પછી ફરી પ્રયત્ન કરો, અથવા સૌથી નીચેનું <b>👥 કોન્ટેક્ટમાંથી પસંદ કરો</b> બટન દબાવો.",
    "That's you. Choose the other volunteer.":
        "એ તો તમે પોતે છો. બીજા સ્વયંસેવકને પસંદ કરો.",
    "{name} already said No to this swap.":
        "આ અદલાબદલી માટે {name} તરફથી ના આવી ગઈ છે.",
    "They haven't used this bot yet. Send them this link. They tap it, then tap <b>START</b> at the bottom, and sign up; then they will see your question.":
        "એ હજી અહીં જોડાયા નથી. નીચેનું પહેલું બટન દબાવીને એમને લિંક મોકલો. એમણે લિંક દબાવવાની છે, પછી સૌથી નીચે <b>START</b> દબાવીને પોતાની વિગતો આપવાની છે. એ પછી એમને તમારો સવાલ દેખાશે.",
    "✅ <b>Sent to {name}.</b>":
        "✅ <b>{name} ને મોકલી દીધું.</b>",
    "✅ Sent to <b>{name}</b>. I'll message you here when they answer. <b>Nothing changes until then.</b>":
        "✅ <b>{name}</b> ને સવાલ મોકલાઈ ગયો. એમનો જવાબ આવે એટલે હું તમને અહીં મેસેજ કરીશ. <b>ત્યાં સુધી કશું બદલાશે નહીં.</b>",
    "⚠️ I couldn't reach <b>{name}</b>.":
        "⚠️ <b>{name}</b> સુધી મેસેજ પહોંચ્યો નહીં.",
    "⚠️ I couldn't reach <b>{name}</b> on Telegram. <b>Nothing was sent.</b> Send them this link instead. They tap it, then tap <b>START</b> at the bottom.":
        "⚠️ Telegram પર <b>{name}</b> સુધી મેસેજ પહોંચ્યો નહીં. <b>કશું મોકલાયું નથી.</b> નીચેનું પહેલું બટન દબાવીને એમને લિંક મોકલો. એમણે લિંક દબાવવાની છે, પછી સૌથી નીચે <b>START</b> દબાવવાનું છે.",
    "👉 Answer {name}":
        "👉 {name} ને જવાબ આપો",
    "{name} cancelled their question about swapping shifts. Nothing has changed for you.":
        "{name} તરફથી આવેલો શિફ્ટની અદલાબદલીનો સવાલ એમણે રદ કર્યો છે. તમારા માટે કશો ફેરફાર થયો નથી.",
    "⏰ <b>{name}</b> is still waiting for your answer.":
        "⏰ <b>{name}</b> હજી તમારા જવાબની રાહ જુએ છે.",
    "🟡 <b>No answer from {name} yet.</b>":
        "🟡 <b>{name} તરફથી હજી જવાબ આવ્યો નથી.</b>",
    "🟡 <b>{name}</b> has not answered your swap question yet.":
        "🟡 <b>{name}</b> તરફથી તમારા અદલાબદલીના સવાલનો જવાબ હજી આવ્યો નથી.",
    "Jai Swaminarayan. {name} asks: can you swap shifts? You take my {give}. I take your {want}. Tap the link and answer Yes or No.":
        "જય સ્વામિનારાયણ. {name} પૂછે છે: શિફ્ટની અદલાબદલી કરશો? તમે મારી શિફ્ટ લો: {give}. હું તમારી શિફ્ટ લઉં: {want}. લિંક દબાવીને હા કે ના જવાબ આપો.",
    "Tap the link, then tap START at the bottom of the chat.":
        "લિંક દબાવ્યા પછી સૌથી નીચે START દબાવો.",
    "That's your own swap. Send it to the volunteer you're swapping with.":
        "આ તો તમારી પોતાની અદલાબદલી છે. આ લિંક જેમની સાથે અદલાબદલી કરવી છે તે સ્વયંસેવકને મોકલો.",
    "Sorry, this swap can't be done here. {name} is on the {theirs} schedule and you are on the {yours} schedule. The two schedules are separate, so a shift can only be swapped with a volunteer on your own side.\n<b>Nothing has changed for you.</b>":
        "માફ કરજો, આ અદલાબદલી અહીં થઈ શકે તેમ નથી. {name} {theirs} વિભાગના શેડ્યૂલમાં છે અને તમે {yours} વિભાગના શેડ્યૂલમાં છો. બંને શેડ્યૂલ અલગ છે, એટલે શિફ્ટની અદલાબદલી પોતાના વિભાગના સ્વયંસેવક સાથે જ થઈ શકે છે.\n<b>તમારા માટે કશો ફેરફાર થયો નથી.</b>",
    "❌ {name} opened your swap, but {name} is on the {theirs} schedule. A shift can only be swapped with a volunteer on your own side ({yours}).\nYour shift {shift} is unchanged.":
        "❌ {name} સાથે આ અદલાબદલી થઈ શકે તેમ નથી, કારણ કે તેઓ {theirs} વિભાગના શેડ્યૂલમાં છે. શિફ્ટની અદલાબદલી પોતાના ({yours}) વિભાગના સ્વયંસેવક સાથે જ થઈ શકે છે.\nતમારી શિફ્ટ એ જ રહેશે: {shift}",
    "This swap is already approved and your form was sent. If you can't do it after all, tap ↩️ I can come below, and tell {name}.":
        "આ અદલાબદલી મંજૂર થઈ ગઈ છે અને તમારું ફોર્મ મોકલાઈ ગયું છે. હવે ન ફાવે તેમ હોય તો નીચે ‘↩️ આવીશ’ દબાવો, અને {name} ને જણાવો.",
    "This swap is already approved and your form was sent. If you can't do it after all, please tell {name} and a coordinator.":
        "આ અદલાબદલી મંજૂર થઈ ગઈ છે અને તમારું ફોર્મ મોકલાઈ ગયું છે. હવે ન ફાવે તેમ હોય તો {name} ને અને કો-ઓર્ડિનેટરને જણાવો.",
    "❌ {name} cancelled the swap. Your shift {shift} is unchanged.":
        "❌ {name} તરફથી અદલાબદલી રદ થઈ. તમારી શિફ્ટ એ જ રહેશે: {shift}",
    "{name} already has a swap for that shift, so this one is no longer open.":
        "એ શિફ્ટ માટે {name} ની બીજી અદલાબદલી ચાલુ છે, એટલે આ હવે ચાલુ નથી.",
    "❌ Tell them No":
        "❌ એમને ના કહો",
    "⚠️ {name} said Yes to your swap, but I can't reach the coordinators right now. The swap is <b>NOT sent</b>.":
        "⚠️ તમારી અદલાબદલી માટે {name} તરફથી હા આવી, પણ અત્યારે કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચતો નથી. અદલાબદલી <b>મોકલાઈ નથી</b>.",
    "⚠️ I couldn't reach the coordinators. <b>Nothing was sent.</b> Please tap Yes again in a few minutes.":
        "⚠️ કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચ્યો નહીં. <b>કશું મોકલાયું નથી.</b> થોડી મિનિટ પછી ફરીથી હા દબાવો.",
    "⚠️ {name} said Yes to your swap, but I couldn't reach the coordinators. <b>Nothing was sent.</b> They will tap Yes again in a few minutes.":
        "⚠️ તમારી અદલાબદલી માટે {name} તરફથી હા આવી, પણ કો-ઓર્ડિનેટર સુધી મેસેજ પહોંચ્યો નહીં. <b>કશું મોકલાયું નથી.</b> તેઓ થોડી મિનિટ પછી ફરીથી હા દબાવશે.",
    "⚠️ That is the shift you take. Pick another one.":
        "⚠️ એ શિફ્ટ તો તમે લો છો. બીજી પસંદ કરો.",
    "OK, your swap is kept. Nothing was changed.":
        "ભલે, તમારી અદલાબદલી ચાલુ રહેશે. કશો ફેરફાર થયો નથી.",
    "OK, no swap.":
        "ભલે, અદલાબદલી નહીં થાય.",
    "OK, no swap. Nothing was changed.":
        "ભલે, અદલાબદલી નહીં થાય. કશો ફેરફાર થયો નથી.",
    "❌ {name} can't swap for {shift}. Your shift is unchanged.":
        "❌ {shift}: અદલાબદલી માટે {name} તરફથી ના આવી. તમારી શિફ્ટ એ જ રહેશે.",
    "❌ {name} cancelled too.":
        "❌ {name} તરફથી પણ રદ થયું છે.",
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
    "Please do not send the form yet.":
        "હમણાં ફોર્મ મોકલશો નહીં.",
    "↩️ Sorry, that was tapped by mistake. Your swap is waiting for a coordinator again.":
        "↩️ માફ કરજો, કો-ઓર્ડિનેટરથી ભૂલથી બટન દબાઈ ગયું હતું. તમારી અદલાબદલી માટે ફરી એમનો જવાબ બાકી છે.",
    "⚠️ <b>This may not be saved.</b> Please call a coordinator.":
        "⚠️ <b>આ કદાચ નોંધાયું નથી.</b> કો-ઓર્ડિનેટરને ફોન કરો.",
    "👉 Tap <b>✅ Confirm</b>. On the page that opens, press <b>Submit</b> at the bottom.":
        "👉 <b>✅ હા, બરાબર છે</b> દબાવો. જે પેજ ખૂલે તેમાં નીચે <b>Submit</b> દબાવો.",
    "⚠️ <b>Not sent.</b> Nobody has been told yet.":
        "⚠️ <b>મોકલાયું નથી.</b> હજી કોઈને જાણ થઈ નથી.",
    "⚠️ <b>Not sent.</b>":
        "⚠️ <b>મોકલાયું નથી.</b>",
    "🤔 You're not on the schedule {when}.":
        "🤔 શેડ્યૂલમાં તમારું નામ નથી: {when}.",
    "<b>Was it another day?</b>":
        "<b>બીજો કોઈ દિવસ હતો?</b>",
    "<b>Was it another day or time?</b>":
        "<b>બીજો કોઈ દિવસ કે સમય હતો?</b>",
    "📅 Yes, pick again":
        "📅 હા, ફરી પસંદ કરું",
    "👍 No, it's right":
        "👍 ના, આ બરાબર છે",
    "OK. A coordinator will ask you which day.":
        "ભલે. કયો દિવસ હતો, એ કો-ઓર્ડિનેટર તમને પૂછશે.",
    "OK, thank you.":
        "ભલે, આભાર.",
    "<b>Cancel this swap?</b>":
        "<b>આ અદલાબદલી રદ કરવી છે?</b>",
    "❌ Yes, cancel it":
        "❌ હા, રદ કરો",
    "No, keep it":
        "ના, ચાલુ રાખો",
    "⏰ <b>{name} has finished.</b> Now you: {shift}":
        "⏰ <b>{name} નું કામ પૂરું થયું.</b> હવે તમારું બાકી છે: {shift}",
    "{name} has sent their form. Yours is still waiting. 👉":
        "{name} નું ફોર્મ મોકલાઈ ગયું છે. તમારું હજી બાકી છે. 👉",
    "⏳ I have not had {name}'s form yet, so the swap is not complete. I have reminded them. If it is urgent, please call a coordinator.":
        "⏳ {name} નું ફોર્મ મને હજી મળ્યું નથી, એટલે અદલાબદલી હજી પૂરી થઈ નથી. મેં એમને યાદ કરાવ્યું છે. ઉતાવળ હોય તો કો-ઓર્ડિનેટરને ફોન કરો.",
    "⏰ No coordinator has answered your swap for {shift} yet. Your shift is unchanged: please come, or call a coordinator.":
        "⏰ તમારી અદલાબદલીનો કો-ઓર્ડિનેટર તરફથી હજી જવાબ આવ્યો નથી: {shift}. તમારી શિફ્ટ એ જ રહેશે, એટલે આવજો, અથવા કો-ઓર્ડિનેટરને ફોન કરો.",
    "⚠️ You are marked off for {old}. Your new shift {new} is <b>NOT confirmed yet</b>. Please check with a coordinator.":
        "⚠️ તમારી રજા નોંધાઈ ગઈ છે: {old}. પણ તમારી નવી શિફ્ટ <b>હજી પાકી થઈ નથી</b>: {new}. કો-ઓર્ડિનેટરને પૂછી લો.",
    "⚠️ Your new shift {new} is <b>NOT confirmed yet</b>. Please check with a coordinator.":
        "⚠️ તમારી નવી શિફ્ટ <b>હજી પાકી થઈ નથી</b>: {new}. કો-ઓર્ડિનેટરને પૂછી લો.",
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
    "Please tap once more.":
        "ફરી એક વાર દબાવો.",
    "⚠️ <b>NOT done yet: one more step</b>":
        "⚠️ <b>હજી કામ પૂરું થયું નથી: એક પગલું બાકી છે</b>",
    "👉 Tap the button below, then press the <b>Submit</b> button at the very bottom of the form.":
        "👉 નીચેનું બટન દબાવો, પછી ફોર્મમાં સૌથી નીચે આવેલું <b>Submit</b> બટન દબાવો.",
    "You are done only when the form page says “Jai Swaminarayan”.":
        "ફોર્મના પાના પર “Jai Swaminarayan” લખેલું દેખાય ત્યારે જ કામ પૂરું થયું ગણાય.",
    "I'll message you here when the form reaches me (usually a minute).":
        "ફોર્મ મારા સુધી પહોંચે એટલે હું અહીં મેસેજ કરીશ (મોટે ભાગે એકાદ મિનિટમાં).",
    "I haven't heard from the form yet.":
        "ફોર્મ હજી મારા સુધી પહોંચ્યું નથી.",
    "✅ Yes, I pressed Submit":
        "✅ હા, Submit દબાવ્યું છે",
    "👉 Open the form again":
        "👉 ફોર્મ ફરી ખોલો",
    "❌ I don't need it":
        "❌ હવે જરૂર નથી",
    "Did you press <b>Submit</b> on the form for {when}?":
        "તમે ફોર્મમાં <b>Submit</b> દબાવ્યું હતું? ({when})",
    "Did you press <b>Submit</b> on the form to say you can come {when}?":
        "તમે આવશો એ જણાવવા ફોર્મમાં <b>Submit</b> દબાવ્યું હતું? ({when})",
    "Did you press <b>Submit</b> on the form for your swap ({when})?":
        "તમારી અદલાબદલી માટે ફોર્મમાં <b>Submit</b> દબાવ્યું હતું? ({when})",
    "Did you press <b>Submit</b>? {when}":
        "<b>Submit</b> દબાવ્યું હતું? {when}",
    "Did you press <b>Submit</b>? You can come: {when}":
        "<b>Submit</b> દબાવ્યું હતું? તમે આવશો: {when}",
    "⏰ I still haven't heard from the form for {when}. Did you press <b>Submit</b> on the form?":
        "⏰ ફોર્મ હજી મારા સુધી પહોંચ્યું નથી: {when}. તમે ફોર્મમાં <b>Submit</b> દબાવ્યું હતું?",
    "I never heard from the form for {when}. If you still can't come, please tell a coordinator or start again.":
        "ફોર્મ મારા સુધી પહોંચ્યું જ નથી: {when}. હજી પણ ન અવાય તેમ હોય તો કો-ઓર્ડિનેટરને જણાવો, અથવા ફરીથી શરૂ કરો.",
    "I never heard from the form for {when} (you can come). If you want to come, please tell a coordinator or start again.":
        "તમે આવશો એ ફોર્મ મારા સુધી પહોંચ્યું જ નથી: {when}. આવવું હોય તો કો-ઓર્ડિનેટરને જણાવો, અથવા ફરીથી શરૂ કરો.",
    "I never heard from the form for your swap ({when}). As far as I know your shift has NOT changed. Please tell a coordinator.":
        "તમારી અદલાબદલીનું ફોર્મ મારા સુધી પહોંચ્યું જ નથી ({when}). મારી જાણ મુજબ તમારી શિફ્ટ બદલાઈ નથી. કો-ઓર્ડિનેટરને જણાવો.",
    "I still have not received your form for {when}. I've told the coordinators so nobody misses it.":
        "તમારું ફોર્મ હજી મને મળ્યું નથી: {when}. કોઈનું ધ્યાન બહાર ન રહે એટલે મેં કો-ઓર્ડિનેટરને જણાવી દીધું છે.",
    "I still have not received your form for {when}. I could not tell the coordinators myself: please tell a coordinator, so nobody misses it.":
        "તમારું ફોર્મ હજી મને મળ્યું નથી: {when}. હું પોતે કો-ઓર્ડિનેટરને જણાવી શક્યો નથી: કોઈનું ધ્યાન બહાર ન રહે એટલે તમે કો-ઓર્ડિનેટરને જણાવો.",
    "✅ You are back on the schedule for {when}.\n⚠️ <b>You have NOT reported new dates yet.</b>":
        "✅ તમે ફરી શેડ્યૂલમાં છો: {when}.\n⚠️ <b>નવી તારીખ જણાવવાની હજી બાકી છે.</b>",
    "⚠️ <b>You have NOT reported new dates yet.</b> (You were changing {when}.)":
        "⚠️ <b>નવી તારીખ જણાવવાની હજી બાકી છે.</b> (તમે આ તારીખ બદલતા હતા: {when})",
    "⚠️ You never reported new dates after cancelling {when}. You are <b>NOT marked off for any new dates</b>. If you will be away, please report it from the menu.":
        "⚠️ {when} ની રજા રદ કર્યા પછી તમે નવી તારીખ જણાવી નથી. <b>નવી કોઈ તારીખ માટે તમારી રજા નોંધાઈ નથી</b>. ન અવાય તેમ હોય તો મેનુમાંથી જાણ કરો.",
    "⚠️ I never got your form for {when}. If you still can't come, tap <b>🤒 Can't come</b>.":
        "⚠️ તમારું ફોર્મ મને મળ્યું નથી: {when}. હજી પણ ન અવાય તો <b>🤒 નહીં અવાય</b> દબાવો.",
    "⚠️ I never got your form to say you can come {when}. If you still want to come, tap <b>🗓 My absences</b>.":
        "⚠️ તમે આવશો એ જણાવતું ફોર્મ મને મળ્યું નથી: {when}. હજી આવવું હોય તો <b>🗓 મારી રજાઓ</b> દબાવો.",
    "⚠️ I never got your swap form, so as far as I know your shift has <b>NOT changed</b>: {when}. Please call a coordinator.":
        "⚠️ તમારી અદલાબદલીનું ફોર્મ મને મળ્યું નથી, એટલે મારી જાણ મુજબ તમારી શિફ્ટ <b>બદલાઈ નથી</b>: {when}. કો-ઓર્ડિનેટરને ફોન કરો.",
    "⚠️ Your form for {when} did not reach me. Please call a coordinator.":
        "⚠️ તમારું ફોર્મ મને મળ્યું નથી: {when}. કો-ઓર્ડિનેટરને ફોન કરો.",
    "<b>Away on another day?</b>":
        "<b>બીજા કોઈ દિવસે નહીં અવાય?</b>",
    "🟡 Nobody has opened your swap question for {shift} yet. It is only sent once you press Send ➤ in their chat.":
        "🟡 તમારી અદલાબદલીનો સવાલ હજી કોઈએ ખોલ્યો નથી: {shift}. એમની ચેટ ખોલીને મોકલવાનું બટન ➤ દબાવો ત્યારે જ એ મોકલાય છે.",
    "Thank you. I have not received it yet. If it has not reached me in {n} minutes, I will tell the coordinators so nobody misses it.":
        "આભાર. ફોર્મ હજી મને મળ્યું નથી. {n} મિનિટમાં ન મળે તો કોઈનું ધ્યાન બહાર ન રહે એટલે હું કો-ઓર્ડિનેટરને જણાવીશ.",
    "Thank you. I have not received it yet. If it has not reached me in {n} minutes, I will message you again.":
        "આભાર. ફોર્મ હજી મને મળ્યું નથી. {n} મિનિટમાં ન મળે તો હું તમને ફરી મેસેજ કરીશ.",
    "OK, {when} is off this list. If you already pressed Submit, the form WAS sent; to undo that use 🤒 Undo: I can't come. Otherwise nothing was sent.":
        "ભલે, આ લિસ્ટમાંથી કાઢી નાખ્યું: {when}. તમે Submit દબાવી દીધું હોય તો ફોર્મ મોકલાઈ ગયું છે; એ પાછું ફેરવવા 🤒 ના, નહીં અવાય દબાવો. નહીંતર કશું મોકલાયું નથી.",
    "OK, {when} is off this list. If you already pressed Submit, your absence WAS sent; to undo it use ↩️ I can come. Otherwise nothing was sent.":
        "ભલે, આ લિસ્ટમાંથી કાઢી નાખ્યું: {when}. તમે Submit દબાવી દીધું હોય તો તમારી રજાની જાણ મોકલાઈ ગઈ છે; એ રદ કરવા ↩️ આવીશ દબાવો. નહીંતર કશું મોકલાયું નથી.",
    "OK, removed: {when}":
        "ભલે, કાઢી નાખ્યું: {when}",
    "Morning (9 to 2:30)":
        "સવારે (9 થી 2:30)",
    "Afternoon (2:30 to 8)":
        "બપોરે (2:30 થી 8)",
    "Morning and afternoon (9 to 8)":
        "સવારે અને બપોરે (9 થી 8)",
    "Vidhi":
        "વિધિ",
    "Site services":
        "સાઇટ સર્વિસ",
    "Desk":
        "ડેસ્ક",
    "{a} or {b}":
        "{a} કે {b}",
    "🙏 <b>We need help</b>":
        "🙏 <b>મદદની જરૂર છે</b>",
    "When can you come?":
        "તમે ક્યારે આવી શકશો?",
    "Can you come?":
        "તમે આવી શકશો?",
    "Both (9 to 8)":
        "બંને (9 થી 8)",
    "✅ Yes, I can come":
        "✅ હા, આવી શકીશ",
    "❌ No, I can't":
        "❌ ના, નહીં અવાય",
    "Please come: <b>{when}</b>":
        "જરૂર આવજો: <b>{when}</b>",
    "Where do you like to help?":
        "તમને ક્યાં સેવા કરવી ગમશે?",
    "✅ <b>Thank you!</b>":
        "✅ <b>આભાર!</b>",
    "Anywhere":
        "ગમે ત્યાં",
    "{shift}: we have enough people.":
        "{shift}: પૂરતા સ્વયંસેવકો છે.",
    "↩️ I can't after all":
        "↩️ હવે નહીં અવાય",
    "You can't come: {when}":
        "તમારાથી નહીં અવાય: {when}",
    "You told us you can't come: {when}":
        "તમે જણાવ્યું છે કે નહીં અવાય: {when}",
    "You are already on the schedule then. Thank you!":
        "ત્યારે તમે શેડ્યૂલમાં છો જ. આભાર!",
    "This is closed now. Thank you!":
        "આ હવે બંધ છે. આભાર!",
    "Thank you! We have enough people now.":
        "આભાર! હવે પૂરતા સ્વયંસેવકો છે.",
    "[button] {wd}, {mon} {day}, {year}":
        "{day} {mon} {year}",
    "[button] {wd}, {mon} {day}":
        "{day} {mon}",
    "{wd}, {mon} {day}, {year}":
        "{wd}, {day} {mon} {year}",
    "{wd}, {mon} {day}":
        "{wd}, {day} {mon}",
    "[button] {wd1}, {mon} {day1}–{wd2}, {mon} {day2}, {year}":
        "{day1}–{day2} {mon} {year}",
    "[button] {wd1}, {mon} {day1}–{wd2}, {mon} {day2}":
        "{day1}–{day2} {mon}",
    "[button] {from_day}–{to_day}":
        "{from_day}–{to_day}",
    "{month} {year}":
        "{month} {year}",
}
# --- END GENERATED ---
