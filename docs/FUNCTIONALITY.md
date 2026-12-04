# India Job Application Agent at a glance

Open the local dashboard at [localhost:8088](http://localhost:8088). The usual flow is **Find a job → Match your CV → Review the draft → Apply → Track the outcome**.

| What you want to do | Where to go and what it does |
|---|---|
| **Find leadership jobs** | **Searches → Load Gmail labels** scans the label you choose. **Other search sources → Find jobs** looks for Manager, Director, and Head roles in AI, analytics, and data science across Gurugram, Delhi NCR, Remote India, and worldwide remote roles open to India. Run on demand or schedule sweeps while Docker is running. |
| **Choose search sources** | **Searches → Search sources** manages employer watchlists for Greenhouse, Lever, Ashby, and Workday. Remotive needs no key. Adzuna and Jooble need API credentials. Automatic LinkedIn discovery uses job-alert emails from connected Gmail. **Last search details** shows results, duplicates, and errors. |
| **Bring in a specific posting** | Paste a link in **Application queue → Prepare an application from a link**. Public pages can prefill job details. Paste missing fields when access is restricted. **Searches → Import a job link or alert** also accepts saved alerts with direct links from LinkedIn, Naukri, iimjobs, Indeed, Hirist, Foundit, and Instahyre. |
| **Organize jobs** | **Jobs** lets you search, filter, save, and review postings. Use **Location** presets for Delhi NCR, India remote, worldwide remote, and missing locations. Confirm missing locations in **Application queue**. The app detects duplicate postings. **Companies** and **Advanced search tools** manage additional employer and search configurations. |
| **Match and prepare a résumé** | In **Application queue**, import Word CV facts or enter them manually, verify the rows, then generate a draft. See the match score and supporting evidence, edit the selected facts and screening answers, and download a tailored two-page PDF. Local matching needs no AI key. |
| **Design a résumé or letter** | **Résumés** lets you edit a base CV, group promotions, and tailor a copy using a job or pasted description. Choose a PDF template or export to Word. Selected PDF layouts support photos, and the editor supports employer logos. **Leadership Impact** adds a Selected Achievements section. **Cover letters** generates editable drafts and exports PDFs. |
| **Review and apply** | Approve the exact draft in **Application queue**. The optional Chrome or Edge extension fills supported fields on approved Greenhouse, Lever, and Ashby postings. On supported Lever forms the extension attaches the approved PDF, shows which approved fields need review, and can submit after a separate confirmation. Other forms use the employer’s submit button. |
| **Track outcomes** | **Applications** records stages, interviews, notes, and status history. Log submission after the employer confirms it. Review recruiter email against a requisition ID, capture India-specific hiring details in the queue, and see trends in **Stats**. |
| **Set up preferences and integrations** | **Persona** holds reusable profile details and Q&A. **Settings** configures Gemini, OpenRouter, Ollama and other model options, plus optional Gmail, Telegram, and appearance settings. |

[Windows setup and detailed feature guide](INDIA-AGENT.md) · [Full project documentation](../README.md)
