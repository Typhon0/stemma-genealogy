// i18n.js — lightweight key/value dictionary, fr (default) + en.
// Persisted in localStorage under "desk.lang". Never stores auth tokens.

const MESSAGES = {
  fr: {
    skip: "Aller au contenu",
    tab_decisions: "Décisions & Lectures",
    tab_searches: "Recherches",
    tab_activity: "Démarches & Activité",
    filter_open: "Ouvertes",
    filter_answered: "Répondues",
    filter_parked: "En attente",
    filter_closed: "Clôturées",
    filter_all: "Toutes",
    empty_queue: "Rien dans la file. Beau travail.",
    empty_workbench: "Sélectionnez un élément dans la file.",
    stale_code: "Le code du Desk a changé sur le disque. Redémarrez proprement (stemma desk stop && stemma desk open).",
    theme: "Thème",
    lang: "Langue",
    // Decisions
    decision: "Décision",
    choose: "Choisir",
    other: "Autre",
    note: "Note",
    note_placeholder: "Note optionnelle…",
    submit: "Valider",
    // HITL
    hitl_pause: "Pause HITL",
    hitl_portal: "Portail",
    hitl_target: "Cible",
    hitl_reason: "Raison",
    hitl_refusal_kind: "Type de refus",
    hitl_suggested_links: "Liens suggérés",
    hitl_continuation: "Suite autorisée",
    hitl_continuation_placeholder: "Décrivez la prochaine étape permise…",
    preset_manual_done: "Fait manuellement",
    preset_retry_browser: "Réessayer dans le navigateur",
    preset_skip_portal: "Ignorer ce portail",
    preset_use_alternative: "Utiliser une alternative",
    resolve_pause: "Résoudre la pause",
    // Arbitration
    arbitration: "Arbitrage",
    word_crop: "Mot décrypté (crop)",
    competing_readings: "Lectures concurrentes",
    line_text: "Texte de la ligne",
    gedcom_consequence: "Conséquence GEDCOM",
    reference: "Référence",
    reference_placeholder: "Référence obligatoire (cote, page, URL…)",
    reference_required: "Une référence est requise pour résoudre un arbitrage.",
    decision_label: "Décision",
    decision_placeholder: "Votre lecture retenue…",
    resolve_arb: "Résoudre l'arbitrage",
    image_changed: "L'image source a changé depuis l'ouverture de cette entrée.",
    image_changed_ok: "J'ai revérifié le crop et j'accepte de résoudre malgré le changement.",
    view_scan: "Voir le scan",
    // Searches
    search: "Recherche",
    open_link: "Ouvrir le lien",
    copy_query: "Copier la requête",
    copied: "Copié !",
    in_link: "Dans le lien",
    left_out: "Non encodé",
    manual_steps: "Étapes manuelles",
    policy_status: "Politique",
    link_status: "Statut du lien",
    verdict: "Verdict",
    verdict_found: "Trouvé",
    verdict_not_found: "Non trouvé",
    verdict_blocked: "Bloqué",
    verdict_skipped: "Passé",
    control: "Contrôle positif",
    control_placeholder: "Preuve que la recherche pouvait aboutir (requis pour « non trouvé »)",
    control_required: "Un contrôle positif est requis pour un verdict « non trouvé ».",
    answer_search: "Enregistrer le verdict",
    attachments: "Pièces jointes",
    drop_files: "Glissez des fichiers ici ou collez (Ctrl+V)",
    upload: "Téléverser",
    delete_file: "Supprimer",
    download: "Télécharger",
    no_attachments: "Aucune pièce jointe.",
    // Activity
    outreach: "Démarche",
    letter: "Lettre",
    visit: "Visite",
    mark_sent: "Marquer envoyée",
    answer: "Répondre",
    park: "Mettre en attente",
    unpark: "Réactiver",
    undo: "Annuler",
    park_reason: "Raison de la mise en attente",
    add_lead: "+ Piste",
    lead_title: "Nouvelle piste",
    lead_text: "Description de la piste",
    lead_text_placeholder: "Ex. : Vu dans le registre de Commune-Test, page 42…",
    lead_submit: "Ajouter la piste",
    close_modal: "Fermer",
    timeline: "Chronologie",
    copy_handoff: "Copier le handoff",
    handoff_copied: "Handoff copié !",
    no_messages: "Aucun message.",
    safety_flag: "Texte externe signalé",
    // Toasts
    done: "Terminé",
    error: "Erreur",
    undo_available: "Annuler",
    // Misc
    loading: "Chargement…",
    priority: "Priorité",
    why: "Pourquoi",
    status: "Statut",
    status_open: "ouverte",
    status_answered: "répondu",
    status_parked: "en attente",
    status_closed: "clôturé",
    created: "Créé",
    who: "Par",
    confirm_delete: "Supprimer cette pièce jointe ?",
  },
  en: {
    skip: "Skip to content",
    tab_decisions: "Decisions & Readings",
    tab_searches: "Searches",
    tab_activity: "Outreach & Activity",
    filter_open: "Open",
    filter_answered: "Answered",
    filter_parked: "Parked",
    filter_closed: "Closed",
    filter_all: "All",
    empty_queue: "Nothing in the queue. Well done.",
    empty_workbench: "Select an item from the queue.",
    stale_code: "The Desk code changed on disk. Restart cleanly (stemma desk stop && stemma desk open).",
    theme: "Theme",
    lang: "Language",
    decision: "Decision",
    choose: "Choose",
    other: "Other",
    note: "Note",
    note_placeholder: "Optional note…",
    submit: "Submit",
    hitl_pause: "HITL Pause",
    hitl_portal: "Portal",
    hitl_target: "Target",
    hitl_reason: "Reason",
    hitl_refusal_kind: "Refusal kind",
    hitl_suggested_links: "Suggested links",
    hitl_continuation: "Allowed continuation",
    hitl_continuation_placeholder: "Describe the permitted next step…",
    preset_manual_done: "Done manually",
    preset_retry_browser: "Retry in browser",
    preset_skip_portal: "Skip this portal",
    preset_use_alternative: "Use an alternative",
    resolve_pause: "Resolve pause",
    arbitration: "Arbitration",
    word_crop: "Word crop",
    competing_readings: "Competing readings",
    line_text: "Line text",
    gedcom_consequence: "GEDCOM consequence",
    reference: "Reference",
    reference_placeholder: "Required reference (call number, page, URL…)",
    reference_required: "A reference is required to resolve an arbitration.",
    decision_label: "Decision",
    decision_placeholder: "Your chosen reading…",
    resolve_arb: "Resolve arbitration",
    image_changed: "The source image changed since this entry was opened.",
    image_changed_ok: "I re-verified the crop and accept resolving despite the change.",
    view_scan: "View scan",
    search: "Search",
    open_link: "Open link",
    copy_query: "Copy query",
    copied: "Copied!",
    in_link: "In link",
    left_out: "Not encoded",
    manual_steps: "Manual steps",
    policy_status: "Policy",
    link_status: "Link status",
    verdict: "Verdict",
    verdict_found: "Found",
    verdict_not_found: "Not found",
    verdict_blocked: "Blocked",
    verdict_skipped: "Skipped",
    control: "Positive control",
    control_placeholder: "Proof the search could succeed (required for 'not found')",
    control_required: "A positive control is required for a 'not found' verdict.",
    answer_search: "Save verdict",
    attachments: "Attachments",
    drop_files: "Drop files here or paste (Ctrl+V)",
    upload: "Upload",
    delete_file: "Delete",
    download: "Download",
    no_attachments: "No attachments.",
    outreach: "Outreach",
    letter: "Letter",
    visit: "Visit",
    mark_sent: "Mark sent",
    answer: "Answer",
    park: "Park",
    unpark: "Unpark",
    undo: "Undo",
    park_reason: "Parking reason",
    add_lead: "+ Lead",
    lead_title: "New lead",
    lead_text: "Lead description",
    lead_text_placeholder: "E.g.: Seen in the Commune-Test register, page 42…",
    lead_submit: "Add lead",
    close_modal: "Close",
    timeline: "Timeline",
    copy_handoff: "Copy handoff",
    handoff_copied: "Handoff copied!",
    no_messages: "No messages.",
    safety_flag: "Flagged external text",
    done: "Done",
    error: "Error",
    undo_available: "Undo",
    loading: "Loading…",
    priority: "Priority",
    why: "Why",
    status: "Status",
    status_open: "open",
    status_answered: "answered",
    status_parked: "parked",
    status_closed: "closed",
    created: "Created",
    who: "By",
    confirm_delete: "Delete this attachment?",
  },
};

let currentLang = "fr";

export function initI18n(boardLang) {
  const stored = localStorage.getItem("desk.lang");
  if (stored === "fr" || stored === "en") {
    currentLang = stored;
  } else if (boardLang === "en" || boardLang === "fr") {
    currentLang = boardLang;
  }
  document.documentElement.lang = currentLang;
  return currentLang;
}

export function getLang() {
  return currentLang;
}

export function setLang(lang) {
  if (lang !== "fr" && lang !== "en") return;
  currentLang = lang;
  localStorage.setItem("desk.lang", lang);
  document.documentElement.lang = lang;
}

export function toggleLang() {
  setLang(currentLang === "fr" ? "en" : "fr");
  return currentLang;
}

export function t(key, vars) {
  const dict = MESSAGES[currentLang] || MESSAGES.fr;
  let text = dict[key] || MESSAGES.fr[key] || key;
  if (vars) {
    for (const [name, value] of Object.entries(vars)) {
      text = text.replaceAll(`{${name}}`, String(value));
    }
  }
  return text;
}
