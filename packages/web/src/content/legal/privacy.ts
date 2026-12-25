import type { LegalDocument } from "./types";

/**
 * The Privacy Policy for the hosted Open Personas service at openpersonas.si.
 *
 * Every product claim here must be true of the code and config. MAINTAINING.md lists
 * the files each section depends on. Text marked [[OWNER: ...]] is a fact only the
 * owner can supply: today only the privacy contact email (D-OWNER-12-10-b (2)). It stays
 * visible on purpose until the owner fills it in.
 */
export const PRIVACY_POLICY: LegalDocument = {
  title: "Privacy Policy",
  version: "1.1.0",
  lastUpdated: "2026-12-25",
  intro: `This policy explains what personal data Open Personas collects, why, who else gets it, how long we keep it, and how you can see, change or delete it. It covers the hosted service at openpersonas.si. The [Terms of Service](/legal/terms) cover how you may use the service.

If you run the open source Open Personas software yourself, this policy does not cover that install. Whoever runs it decides what happens to the data.`,
  sections: [
    {
      id: "controller",
      heading: "Who is responsible for your data",
      body: `The controller of your personal data is Hessnawi Solutions, a business registered in Norway, at Okseviga 15, 4770 Høvåg, Norway ("we", "us").

For any question about your data, or to use any of your rights, write to [[OWNER: privacy contact email]].`,
    },
    {
      id: "what-we-collect",
      heading: "What we collect",
      body: `**What you have to give us.** To have an account: an email address and a password. To buy a plan or a pack: your billing address and payment details. Without them we cannot give you the account or take the payment. Everything else in this list that comes from you is your choice.

**Your account.** Your email address, your password (held by our sign-in provider, Clerk, never by us in readable form), the first and last name you give us, and your time zone. The web app takes the time zone from your browser once, so that "tomorrow at 9" means 9 where you are; you can change it in Settings.

**What you create and say.** Everything you put into Open Personas and everything your personas produce for you:

- your personas: their names, descriptions, instructions and settings, and the design of their hologram (the 3D figure that shows them);
- your conversations: the messages you write and the replies you get;
- your personas' memory: facts, events and summaries they keep from your conversations, the links between them, and earlier versions of a memory you corrected. The facts and links are shared between your own personas, never with other users;
- files you upload and files your personas create. When you upload a large picture (longer side over 1,568 pixels), we make it smaller, and that removes its location and camera data (EXIF). A smaller picture is kept as you sent it, with any such data in it;
- tasks, schedules and reminders, with the time zone they run in, the results of runs, and the approvals you give or refuse;
- the services you connect, the id, phone number or email address you use on a chat app you connect, and the messages a persona reads or sends through them;
- if you use a persona in Claude, the turns and facts that Claude sends back to be saved (see "Using a persona in Claude").

**Voice.** Voice is not available yet. When it launches and you use it, your speech is turned into text and the persona's reply is turned into speech. We keep the text of what was said, not the recording. See "Voice" below.

**Payments.** If you buy a plan or a credit pack: your name, email, billing address, the plan you are on, your payments and invoices, and your request that a purchase start right away, with the time you made it and which version of the wording you saw. That request is kept with the purchase at Stripe. If you turn on auto top-up, we also keep your request with your plan in our database, and copy it onto each top-up invoice at Stripe. Your card details go straight to Stripe. We never see or store your full card number.

**Your consent to sensitive data.** Each answer you give about whether we may process sensitive information you share (see the next section): the answer, when you gave it, and which version of the wording you saw. We keep the history of your answers, and erase all of it with your account.

**Usage.** For each turn and task: the time, which model answered, how much text it read and wrote, and what it cost. We use this to charge credits correctly and to show you your usage in Settings.

**Activity records.** A record of actions in your account, such as a memory changed, a tool used or an approval given, with the time. They let you and us see what happened and when.

**Technical data.** Our servers log requests (time, IP address, the path requested, errors) to keep the service secure and working. Our own performance measurements record the route, the status and the time taken, without your account.

**A wellbeing marker.** If you tell a persona about something in a sensitive area (see "Wellbeing and safety"), we record that a disclosure happened in that conversation: your account, the persona, the conversation and the time. The marker holds no category and no text. A message caught by the crisis check (see "Wellbeing and safety") does not create a marker on its own. Separately, a fact that a persona remembers in a sensitive area is labelled with its area so the wellbeing rules can apply to it. Turns saved from Claude get no marker and no label.`,
    },
    {
      id: "how-we-use",
      heading: "Why we use it, and on what legal basis",
      body: `We only use your data to run Open Personas for you, to charge for it, and to keep it safe. The GDPR legal bases are:

- **To provide the service you signed up for** (performance of a contract, GDPR Article 6(1)(b)): your account, your personas, conversations, memory, files, tasks, connected services (Claude included), voice and usage data.
- **To meet legal duties** (legal obligation, Article 6(1)(c)): keeping invoices and payment records under Norwegian bookkeeping law.
- **To keep the service secure and working** (legitimate interests, Article 6(1)(f)): request logs, abuse prevention, and the audit records that show what changed in your account and when. Our interest is a service that works and is safe; you can object (see "Your rights").
- **Sensitive information you choose to share** (Article 9): you may tell a persona about your health or other special categories of data, such as your sex life or sexual orientation, your religious or philosophical beliefs, your political opinions, trade union membership, racial or ethnic origin, or genetic or biometric data. We ask for your explicit consent (Article 9(2)(a)) before we process it, and use it only to give you the service you asked for. The web app explains what sensitive data is, why we process it and how you can delete it, and asks whether you agree before you chat there. It asks again if we change that wording. Messages you send through a connected app or through Claude are not held back while you have not answered. We record each answer, when you gave it and which version of the wording you saw, and erase all of them when you delete your account. If you do not agree, you can still chat, but please do not share such information: a persona reads and remembers every message the same way, so if you share it anyway, forget the memory or delete the conversation (see "Deleting your data"). You can change your answer at any time in Settings. Withdrawing consent does not affect what was done before; to remove sensitive information you already shared, forget the memory, delete the conversation or delete the persona (see "Deleting your data"). The wellbeing rules below limit what a persona does with it.

We do not sell your data. We do not use it for advertising. We do not use your content to train AI models.

**No automated decisions about you** (Article 22). We make no decisions with legal or similarly significant effects about you by automated means.`,
    },
    {
      id: "ai-providers",
      heading: "How your conversations reach the AI models",
      body: `A persona's replies are written by large language models run by other companies. To write a reply, we send the model what it needs for that turn: the persona's instructions, the recent conversation, memories that are relevant to it, the results of any tools it used, and any image or part of a file you shared that the reply needs.

Models are also called for other work the service does for you, and each call gets only the text that work needs:

- building and updating your personas' memory from your conversations, and shortening long conversations into summaries;
- writing and refreshing conversation titles;
- spotting when you ask for a task, running it, and preparing the actions you are asked to approve;
- drafting or changing a persona when you ask for it, and suggesting tools for it;
- designing the hologram of a new persona, or a new hologram when you ask for one, from the persona's name, role, background and look;
- turning a reply into a file when you ask for it;
- looking for something a persona could bring up on its own.

The text of a document you upload is read out on our own servers, not by a model.

This is true for all of these requests:

- We send them through **OpenRouter**, which passes them to the company that runs the chosen model (for example Anthropic, Google, OpenAI, DeepSeek, Moonshot, Z.ai, Qwen, NVIDIA or others). Which company serves a turn depends on the model and on availability. If a model fails or is too slow, the same request goes to another one, so more than one company can get it.
- We do not send your email address or your account id with these requests. The persona's instructions can include the name you gave us, so it can address you by it.
- **Paid plans.** While you are on a paid plan and its payment is up to date, we ask OpenRouter to send your requests only to companies that, under their own published policies, do not store your prompts or use them for training.
- **Free plan.** The free plan uses free models offered through OpenRouter. This also applies if you buy a credit pack without a paid plan, and while a paid plan is on hold after a failed payment. The companies that offer free models may keep your prompts and use them to train or improve their models, under their own terms. If that matters to you, do not share anything on the free plan that you would not want them to see, or use a paid plan.
- **Pictures and holograms.** These come from paid models on every plan, the free plan too. For them we ask OpenRouter for the same thing as on a paid plan.
- Each provider handles the data under its own terms. We do not use your content to train models ourselves, and we do not give it to anyone for that purpose.

Memory search runs on our own servers. The models that find relevant memories, and the one that spots signs of a crisis, run on our own servers too, and your text does not leave them for those steps.`,
    },
    {
      id: "claude",
      heading: "Using a persona in Claude",
      body: `You can connect Open Personas to Claude, the AI app made by Anthropic, and talk with your own personas there. This happens only if you add Open Personas in Claude and sign in.

- **Signing in.** You sign in through Clerk and allow Claude to use your account. That can also give Claude your name and email address.
- **What goes to Claude.** The names and roles of your personas. And for each message you write there: the persona's instructions, your name, and what the persona remembers that fits the message. That can include sensitive things you told the persona before.
- **Who handles it there.** Claude writes the replies, under your own Claude account. What Claude gets goes to Anthropic, a company in the United States, under your terms with them. If you use a persona on a page in Claude that someone else made, that page gets the same text and decides what it does with it.
- **What comes to us.** Your message and up to 40 earlier messages of that chat, so we can find what the persona remembers about them. We do not store them. When the reply is ready, Claude can send us the turn to save: your message, the reply and up to ten short facts. We store that in the persona's memory, not as a conversation, and the persona can recall it when you chat in the app.
- **A crisis.** If a message shows clear signs of a crisis, we send Claude the fixed crisis message (see "Wellbeing and safety") in place of the persona's instructions. We cannot control how it is shown there.
- **Stopping.** Remove Open Personas in Claude's settings. An access that was already given can keep working for up to a day. Saved turns stay in the persona's memory until you forget them (see "Deleting your data").`,
    },
    {
      id: "voice",
      heading: "Voice",
      body: `Voice (calls, reading a reply aloud, and dictating a message) is not available on the hosted service yet. When voice launches, it will work like this, and we will update this section if anything changes:

- Voice will run on our own voice server in the EU, hosted by **Microsoft Azure** in Belgium (Belgium Central), which streams the audio of a call over our own LiveKit server.
- **Speech to text.** Your audio is streamed to **Gladia**, which returns the text.
- **Text to speech.** The persona's reply text is sent to **ElevenLabs**, which returns the audio. Open Personas also supports **Cartesia**, which we will not use when voice launches. If we start using it, it will get the same reply text and we will add it here.
- We keep the transcript of a call as part of the conversation. We do not keep the audio recording.`,
    },
    {
      id: "sharing",
      heading: "Who else gets your data",
      body: `We use these companies (our processors) to run the service. Each gets only what it needs for its job.

| Company | What it does for us | What it gets | Where |
| --- | --- | --- | --- |
| Oracle Cloud | Hosts our servers, database, files and nightly backups | Everything stored in Open Personas | EU (Frankfurt, Germany) |
| Vercel | Hosts the web app | Your requests to the web app, including your IP address. The app builds its pages on Vercel's servers, so what a page shows you, such as your conversations, personas and memory, passes through them | The app runs in Frankfurt, Germany; pages are delivered through Vercel's worldwide network, and Vercel, a US company, may also process data in the United States |
| Clerk | Sign-in and account security | Your email and password at sign-up, sign-in sessions and devices, a name only if you enter one in Clerk's profile screen, and the access you give Claude if you connect it | United States |
| Stripe | Payments, invoices and tax | Name, email, billing address, card details, payments | EU (Stripe Payments Europe, Ireland), with transfers to the United States and other countries where Stripe operates |
| OpenRouter | Routes requests to AI models | The content of each model request (see above) | United States |
| AI model companies, through OpenRouter | Write the replies and do the other work listed above. OpenAI also makes the pictures a persona makes for you | The content of each model request | Mostly United States, some elsewhere |
| Cloudflare (Workers AI) | Makes a picture when OpenAI's picture model is not available | What the picture should show, and the persona's visual style | The United States and other countries where Cloudflare operates |
| Tavily | Web search, when a persona searches the web | The search words the persona chose | United States |
| E2B | Runs code in an isolated sandbox, when a persona runs code or makes a file | The code, and the files that go with it (see "Running code" below) | United States |
| Postmark | Carries email, if you connect the email channel | Sender, recipient, subject and text of each email | United States |
| Twilio | Carries SMS and WhatsApp messages, if you use a persona there. The app still shows both as coming soon | The messages a persona sends there and the messages you write there, with your phone number | United States |
| Microsoft Azure | Will host our voice server, when voice launches | The audio and text of a voice call while it runs, and the persona, memories and conversation the call needs, read from our database over an encrypted link | EU (Belgium Central) |
| Gladia | Will turn speech into text, when voice launches | The audio of what you say | France (EU), and other countries where it operates |
| ElevenLabs | Will turn replies into speech, when voice launches | The text of the persona's spoken replies | United States |

**Only when you use them.** Apart from hosting, sign-in, payments and the AI models, the companies above get data only when you use the feature they serve. In more detail:

- **Messaging and email you connect**: Telegram, Discord and Slack get the messages a persona sends there and send us the messages you write there, under their own terms. For the email channel, Postmark carries the emails in both directions. For SMS and WhatsApp, Twilio carries the messages in both directions, and WhatsApp gets its messages under its own terms.
- **Web search**: when a persona searches the web, the search words it chose go to Tavily.
- **Web pages**: when a persona reads a web page, our server fetches that page from its website.
- **Exchange rates**: when a persona converts money, our server asks Frankfurter (frankfurter.dev) for the rate. It gets only the two currencies, nothing about you.
- **Running code**: when a persona runs code, the code goes to E2B, with the documents attached to that conversation, the pictures in your message and the persona's own working files. Files a persona makes, such as a PDF, are made there too.
- **Pictures**: when a persona makes a picture for you, what the picture should show and the persona's visual style go through OpenRouter to a picture model from OpenAI. If that model is not available, they go to Cloudflare Workers AI instead.
- **Tools you add**: if you connect a tool or server, it gets what the persona sends it. For example, if you connect GitHub (you sign in to GitHub to allow it), GitHub gets the requests the persona makes there.
- **Claude**: if you use a persona in Claude, Anthropic gets the persona and what it remembers, under your own Claude account (see "Using a persona in Claude").

**Loaded by your browser.** Your browser gets some things straight from other websites, and each of them sees your IP address:

- the PDF viewer from unpkg.com, when you open a PDF;
- the text editor from cdn.jsdelivr.net, when you edit a persona as raw YAML;
- a picture from another website, when a reply or a file shows one.

**Others.** We share data with authorities only when the law requires it. If the business is sold or merged, your data would move with it under this policy, and we would tell you first.`,
    },
    {
      id: "transfers",
      heading: "Data sent outside the EEA",
      body: `Our servers and database are in the EU. Some processors above are based in the United States or reach it, mainly OpenRouter and the AI model companies, Vercel, Clerk, Stripe, Cloudflare, Tavily, E2B, Postmark, Twilio and, when voice launches, ElevenLabs. The processors we use today work for us under a data processing agreement, except Tavily and E2B: they give theirs on request, and we do not have it in place yet. Tavily gets data only when a persona searches the web, and E2B only when a persona runs code. When data goes to a country without an EU adequacy decision, the transfer relies on the EU-US Data Privacy Framework where the company is certified under it, and otherwise on the European Commission's Standard Contractual Clauses in our data processing agreement with that company. For Tavily and E2B that safeguard comes with the agreement we do not have yet.

- **Data Privacy Framework**: Oracle, Vercel, Clerk, Stripe, Cloudflare, Microsoft, Postmark, Twilio and ElevenLabs state that they are certified under it.
- **Standard Contractual Clauses**: OpenRouter, and any company above when its certification does not cover a transfer.

You can ask us for a copy of the safeguards that apply.`,
    },
    {
      id: "retention",
      heading: "How long we keep it",
      body: `| Data | How long |
| --- | --- |
| Your account, personas, conversations, memory, files, schedules and the tools you added | Until you delete them, or delete your account. "Deleting your data" says what can stay longer |
| Tasks, with their results and your approvals, and your notifications | Until you delete the persona or your account. You can cancel a task, but not delete it on its own |
| The name and timing of a schedule you deleted or changed, and which suggestions you turned down or did not answer | Until you delete your account. We keep this so a persona does not do the same again |
| The id, phone number or email address you used on a chat app you connected | Until you delete your account, also after you disconnect the app |
| A memory you tell a persona to forget | Removed when you forget it |
| Per-turn usage records | Until you delete the conversation, the persona or your account |
| Your credit history: how much was charged, for what kind of use, and when | Until you delete your account |
| Activity records | Until you delete your account. After that they are kept with no end date, without their content and with your account id replaced |
| The wellbeing marker | Until you delete the persona or your account |
| Your answers about sensitive information, and their history | Until you delete your account |
| Your request that a purchase or an automatic top-up start right away | With the purchase at Stripe, for as long as invoices and payment records are kept. The auto top-up request is also kept with your plan until you delete your account |
| Server request logs | No fixed period. They are rotated by size (at most 250 MB per service, and 500 MB of system log), so older entries are overwritten as new ones arrive |
| Nightly backups, and the database copy made before each update | About 16 days, then deleted. If a nightly backup fails, old ones stay until the next one succeeds |
| Invoices and payment records | At least 5 years from the end of the financial year they belong to, as Norwegian bookkeeping law requires, even after you delete your account |
| The record that a deletion happened | Kept, so a deleted account cannot be used again by mistake. It holds ids, dates and counts, not your content |`,
    },
    {
      id: "deletion",
      heading: "Deleting your data",
      body: `**Correct or forget a memory.** You can open your personas' memory, see what they keep, correct a memory, or forget it. Forgetting removes the memory, anything merged into it, and the conversation memory it came from; you see what will go before you confirm. A forgotten memory is removed, not hidden.

**Forget what was saved from Claude.** Turns saved from Claude are in Memory, under Episodic, marked "Saved from Claude". You can forget a whole turn, which removes its facts too, or a single fact. Memory lists the newest 1,000 turns for each persona. To remove older ones, delete the persona or write to us.

**Delete a conversation.** Deleting a conversation removes its messages and the documents attached to it. Two things stay in the persona's Files until you delete them there: a copy of each document you attached, and the pictures and files from that conversation. Tasks you started there stay too. What the persona remembers from the conversation stays too, unless you tick the option to forget the conversation's memory. That also removes the facts a persona learned only from that conversation, and removes the conversation as a source of facts that something else in Memory also supports; the dialog shows how many facts go before you confirm. A fact that stays because something else also supports it can still contain wording from the deleted conversation. Correct or forget it in Memory to remove that too.

**Delete a file.** Deleting a file in Files removes it. If you attached it to a conversation as a document, the persona can still use its text there until you delete that conversation too.

**Change a persona.** If you remove a fact or an opinion that you wrote into a persona, the persona can still recall it until you delete the persona.

**Disconnect a chat app.** Your personas can no longer be reached there. We still keep the id, phone number or email address you used there until you delete your account.

**Delete a persona.** Deleting a persona removes it at once, with its conversations, its files, its tasks, its wellbeing markers and the memories that came only from it. Memories your other personas also hold stay with them, without the deleted persona's part. Activity records about it (without their content) stay until you delete your account. It cannot be undone.

**Delete your account.** You can delete your account in Settings, or delete it from the account screen of our sign-in provider; either way starts the same deletion. It happens at once, with no grace period, and removes every persona and everything in it. Your plan is cancelled and your saved cards are removed. If a step fails, the deletion keeps retrying until it finishes.

**What we keep after you delete your account.**

- Invoices and payment records, for at least the 5 years Norwegian bookkeeping law requires. We replace your account id in them with a pseudonymous deletion id. They still hold the Stripe customer id, and Stripe's customer record still holds your name and email. They hold amounts, dates and payment ids, never your conversations or personas.
- Stripe keeps its own copy of your invoices and its customer record (name, email, billing address) under its own retention rules.
- Activity records, with your account id replaced and their content removed, with no end date.
- The record that the deletion happened (ids, dates and counts).

**Backups.** Deleted data can stay in our nightly backups, and in the database copy we make before each update, for about 16 days, or longer if a nightly backup fails, until those copies are deleted. Backups are only used to recover the service after a failure.`,
    },
    {
      id: "wellbeing",
      heading: "Wellbeing and safety",
      body: `People sometimes tell a persona about hard things. Open Personas has rules for that.

- **Sensitive areas.** The areas we treat as sensitive are: self harm and suicide, eating disorders, a mental health crisis, abuse and violence, and addiction. Serious illness, grief and ordinary health information are not treated this way.
- **Care with those memories.** A fact that a persona remembers in a sensitive area is labelled with its area. When it writes down a fact about self harm, it leaves the method out. This cannot catch every case. The words you wrote yourself stay in the conversation, and in what the persona remembers of it, until you delete them.
- **No initiative after a disclosure.** A persona never starts something on its own (a message or a suggestion you did not ask for) that draws on a memory in a sensitive area. And once you have shared something in a sensitive area in a conversation, the persona takes no initiative in that conversation. This stays in place even if you delete that memory, because deleting it is not a sign that it is fine to bring it up. Only deleting the persona or your account removes the marker. You can also tell us, from the conversation's menu, that it is fine for the persona to bring that conversation up again: it may then draw on the memories it learned there when it reaches out to you, but never on a memory in a sensitive area, on the conversation's own messages or on tasks you started there, and sharing something sensitive there again holds it back again. You can undo this at any time. Turning it on or off adds an activity record that says only that a conversation setting changed, with the time. If you delete the persona or your account, that record is kept, like other activity records, but holds only the action, an account id and the time, not which conversation or persona it was about. A message caught by the crisis check below does not, on its own, turn this on.
- **Crisis.** If a message shows clear signs of a crisis, the persona does not answer in character. Instead you get a fixed message that says it is an AI and points you to a crisis line (findahelpline.com lists one for your country) and to your local emergency number. Softer signs of distress tell the persona to answer gently and put your safety first. This check runs on our own servers. It cannot catch every case.

Open Personas is not a medical or emergency service. If you are in danger, contact your local emergency number.`,
    },
    {
      id: "rights",
      heading: "Your rights",
      body: `Under the GDPR you have the right to:

- **access** your data and get a copy of it;
- **correct** data that is wrong. You can edit your profile and your personas yourself, and correct or delete what a persona remembers;
- **delete** your data (see "Deleting your data");
- **take your data with you** (portability): a copy of the data you gave us in a common machine readable format. There is no export button yet: email [[OWNER: privacy contact email]] and we send it within one month, as the GDPR requires.
- **object** to processing we do on the basis of our legitimate interests;
- **restrict** processing while a question about your data is being settled. Email us and we answer within one month;
- **withdraw consent** at any time, where we rely on it, without affecting what was done before.

To use any right, write to [[OWNER: privacy contact email]]. We answer within one month, and tell you if we need more time. We may ask you to confirm it is your account.

**Complaints.** You can complain to Datatilsynet, the Norwegian Data Protection Authority (datatilsynet.no). You can also complain to the data protection authority in the EEA country where you live or work. We would like the chance to sort it out first, so please write to us.`,
    },
    {
      id: "cookies",
      heading: "Cookies and browser storage",
      body: `We use only what the app needs to work:

- **Sign-in cookies** set by Clerk to keep you signed in and to protect your account.
- **A language cookie** that remembers the language you picked, for one year.
- **Browser storage** on your device that remembers display choices (theme, sidebar, how a file is shown, whether a hologram is shown), the last five places you opened from the command menu, notices you closed or already saw, and your most recent notifications so they show without a reload. It stays in your browser, and clearing the site's data in your browser removes it.

We do not use advertising or analytics cookies or scripts, in the app or on our website at openpersonas.si, and we do not track you across other websites.`,
    },
    {
      id: "security",
      heading: "How we protect it",
      body: `Your data is stored on our own servers in the EU. Connections are encrypted with TLS. Access to the servers is limited to the people who run the service. Each request is checked against your account, and the database enforces row level security, so one user cannot read another's data. Credentials for tools you connect are stored encrypted. Secrets such as service keys are kept out of the code and away from the tools a persona runs.

No system is perfectly secure. If a breach puts your data at risk, we will tell you and the supervisory authority as the law requires.`,
    },
    {
      id: "children",
      heading: "Children",
      body: `Open Personas is not meant for children. You must be at least 18 years old to create an account. If you think someone under 18 has given us personal data, write to us and we will delete it.`,
    },
    {
      id: "changes",
      heading: "Changes to this policy",
      body: `We update this policy when the product or the law changes. Each version has a number and a date at the top of this page. If a change matters for how your data is used, we will tell you before it takes effect.`,
    },
  ],
};
