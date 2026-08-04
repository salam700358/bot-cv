#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Générateur de CV Telegram — version professionnelle.

Lancement (Termux) :
    pip install pyTelegramBotAPI fpdf2
    export BOT_TOKEN="123456:ABC..."
    export ADMIN_ID="123456789"
    export NUMERO_PAIEMENT="90 00 00 00"
    python cv_bot.py

Toutes les valeurs sensibles se configurent via variables d'environnement.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

import telebot
from telebot import types
from fpdf import FPDF

# ============================================================
# CONFIGURATION
# ============================================================


def _env(key: str, default: Optional[str] = None, required: bool = False) -> str:
    value = os.getenv(key, default)
    if required and not value:
        raise SystemExit(
            f"[CONFIG] La variable d'environnement {key} est obligatoire. "
            f'Exemple : export {key}="..."'
        )
    return value or ""


BOT_TOKEN = _env("BOT_TOKEN", required=True)
ADMIN_ID = int(_env("ADMIN_ID", "0"))
NUMERO_PAIEMENT = _env("NUMERO_PAIEMENT", "(numéro non configuré)")
DB_PATH = _env("DB_PATH", "cv_bot.db")

CREDITS_GRATUITS = int(_env("CREDITS_GRATUITS", "5"))
COUT_CV = int(_env("COUT_CV", "5"))

# Anti-spam : délai minimal (secondes) entre deux messages traités par utilisateur.
ANTI_SPAM_DELAI = float(_env("ANTI_SPAM_DELAI", "0.4"))

# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("cv_bot")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ============================================================
# BASE DE DONNÉES
# ============================================================


class Database:
    """Accès SQLite thread-safe avec verrou et connexion persistante."""

    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    @contextmanager
    def _cursor(self):
        with self._lock:
            cur = self._conn.cursor()
            try:
                yield cur
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            finally:
                cur.close()

    def _init_schema(self) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS utilisateurs (
                    telegram_id  INTEGER PRIMARY KEY,
                    credits      INTEGER NOT NULL DEFAULT 0,
                    nb_cv        INTEGER NOT NULL DEFAULT 0,
                    cree_le      TEXT NOT NULL,
                    vu_le        TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id  INTEGER NOT NULL,
                    montant      INTEGER NOT NULL,
                    motif        TEXT NOT NULL,
                    date         TEXT NOT NULL
                )
                """
            )

    # -- Utilisateurs ------------------------------------------------------

    def assurer_utilisateur(self, telegram_id: int) -> None:
        now = _now()
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO utilisateurs (telegram_id, credits, cree_le, vu_le)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(telegram_id) DO UPDATE SET vu_le = excluded.vu_le
                """,
                (telegram_id, CREDITS_GRATUITS, now, now),
            )

    def get_credits(self, telegram_id: int) -> int:
        self.assurer_utilisateur(telegram_id)
        with self._cursor() as cur:
            cur.execute(
                "SELECT credits FROM utilisateurs WHERE telegram_id = ?",
                (telegram_id,),
            )
            row = cur.fetchone()
            return int(row["credits"]) if row else 0

    def modifier_credits(self, telegram_id: int, montant: int, motif: str) -> int:
        """Ajoute (positif) ou retire (négatif) des crédits, journalise, renvoie le solde."""
        self.assurer_utilisateur(telegram_id)
        with self._cursor() as cur:
            cur.execute(
                "UPDATE utilisateurs SET credits = credits + ? WHERE telegram_id = ?",
                (montant, telegram_id),
            )
            cur.execute(
                "INSERT INTO transactions (telegram_id, montant, motif, date) "
                "VALUES (?, ?, ?, ?)",
                (telegram_id, montant, motif, _now()),
            )
            cur.execute(
                "SELECT credits FROM utilisateurs WHERE telegram_id = ?",
                (telegram_id,),
            )
            return int(cur.fetchone()["credits"])

    def incrementer_cv(self, telegram_id: int) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE utilisateurs SET nb_cv = nb_cv + 1 WHERE telegram_id = ?",
                (telegram_id,),
            )

    def statistiques(self) -> dict:
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n, COALESCE(SUM(credits),0) AS c, "
                        "COALESCE(SUM(nb_cv),0) AS cv FROM utilisateurs")
            row = cur.fetchone()
            return {"utilisateurs": row["n"], "credits_total": row["c"], "cv_total": row["cv"]}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


db = Database(DB_PATH)

# ============================================================
# DÉFINITION DES CHAMPS DU CV
# ============================================================


@dataclass
class Champ:
    cle: str
    question: str
    valider: Optional[Callable[[str], Optional[str]]] = None  # renvoie None si OK, sinon message d'erreur
    optionnel: bool = False


def valider_email(v: str) -> Optional[str]:
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v.strip()):
        return None
    return "Adresse email invalide. Exemple : prenom@gmail.com"


def valider_telephone(v: str) -> Optional[str]:
    chiffres = re.sub(r"[^\d]", "", v)
    if 6 <= len(chiffres) <= 15:
        return None
    return "Numéro de téléphone invalide. Entre 6 et 15 chiffres."


def valider_date(v: str) -> Optional[str]:
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            datetime.strptime(v.strip(), fmt)
            return None
        except ValueError:
            continue
    return "Date invalide. Format attendu : JJ/MM/AAAA (ex: 08/09/2000)."


def valider_non_vide(v: str) -> Optional[str]:
    return None if v.strip() else "Ce champ ne peut pas être vide."


CHAMPS_CV: list[Champ] = [
    Champ("nom", "Quel est ton <b>NOM</b> ?", valider_non_vide),
    Champ("prenom", "Quel est ton <b>Prénom</b> ?", valider_non_vide),
    Champ("date_naissance", "Ta <b>date de naissance</b> ? (ex: 08/09/2000)", valider_date),
    Champ("lieu_naissance", "Ton <b>lieu de naissance</b> ?", valider_non_vide),
    Champ("sexe", "Ton <b>sexe</b> ? (Masculin / Féminin)", valider_non_vide),
    Champ("nationalite", "Ta <b>nationalité</b> ?", valider_non_vide),
    Champ("situation_matrimoniale", "Ta <b>situation matrimoniale</b> ? (ex: Célibataire)", valider_non_vide),
    Champ("adresse", "Ton <b>adresse</b> (quartier, ville) ?", valider_non_vide),
    Champ("telephone", "Ton <b>numéro de téléphone</b> ?", valider_telephone),
    Champ("email", "Ton <b>adresse email</b> ?", valider_email),
    Champ(
        "personne_a_prevenir",
        "<b>Personne à prévenir</b> en cas d'urgence ?\n(nom + téléphone, ex: Aouda Byao - 90 97 98 44)",
        valider_non_vide,
    ),
    Champ(
        "cursus_scolaire",
        "Ton <b>cursus scolaire</b>, une ligne par étape.\n\n"
        "Exemple :\n"
        "2006-2012 : CEPD à EPL le miroir\n"
        "2012-2017 : BEPC au Lycée de Tokoin 2\n\n"
        "Écris tout ton cursus en un seul message :",
        valider_non_vide,
    ),
    Champ(
        "formation",
        "As-tu suivi des <b>formations complémentaires</b> ?\n"
        "(certifications, stages, formations en ligne...)\n"
        "Une ligne par formation. Si aucune, écris : <i>Aucune</i>",
        valider_non_vide,
    ),
    Champ(
        "aptitudes",
        "Tes <b>aptitudes et qualités</b> ?\n(ex: Capacité d'adaptation, sociable, dynamique...)",
        valider_non_vide,
    ),
    Champ(
        "centres_interet",
        "Tes <b>centres d'intérêt</b> ?\n(ex: Sport, Internet, Lecture...)",
        valider_non_vide,
    ),
]

CHAMPS_PAR_CLE = {c.cle: c for c in CHAMPS_CV}

# ============================================================
# SESSIONS (machine à états en mémoire)
# ============================================================


@dataclass
class Session:
    etape: int = 0
    data: dict = field(default_factory=dict)
    en_confirmation: bool = False
    dernier_message: float = 0.0


sessions: dict[int, Session] = {}
sessions_lock = threading.Lock()


def get_session(uid: int) -> Optional[Session]:
    with sessions_lock:
        return sessions.get(uid)


def set_session(uid: int, session: Optional[Session]) -> None:
    with sessions_lock:
        if session is None:
            sessions.pop(uid, None)
        else:
            sessions[uid] = session


# ============================================================
# GÉNÉRATION DU PDF
# ============================================================

COULEUR_ACCENT = (30, 58, 138)   # bleu profond
COULEUR_TEXTE = (33, 37, 41)     # gris très foncé
COULEUR_LABEL = (73, 80, 87)     # gris moyen


class CVPdf(FPDF):
    def __init__(self, nom_complet: str) -> None:
        super().__init__()
        self.nom_complet = nom_complet
        self.set_auto_page_break(auto=True, margin=18)
        self.set_margins(20, 18, 20)

    def footer(self) -> None:
        self.set_y(-15)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(150, 150, 150)
        self.cell(0, 10, f"CV de {self.nom_complet} — Page {self.page_no()}", align="C")


def _txt(valeur: str) -> str:
    """Sécurise le texte pour les polices core (latin-1) de fpdf2."""
    if valeur is None:
        return ""
    return valeur.encode("latin-1", "replace").decode("latin-1")


def generer_pdf_cv(data: dict) -> str:
    nom_complet = f"{data['prenom']} {data['nom'].upper()}".strip()
    pdf = CVPdf(nom_complet)
    pdf.add_page()

    # -- En-tête -----------------------------------------------------------
    pdf.set_font("Helvetica", "B", 22)
    pdf.set_text_color(*COULEUR_ACCENT)
    pdf.cell(0, 12, _txt(nom_complet.upper()), ln=True, align="C")

    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*COULEUR_LABEL)
    contact = f"{data['telephone']}  |  {data['email']}  |  {data['adresse']}"
    pdf.cell(0, 6, _txt(contact), ln=True, align="C")
    pdf.ln(2)
    pdf.set_draw_color(*COULEUR_ACCENT)
    pdf.set_line_width(0.6)
    pdf.line(20, pdf.get_y(), 190, pdf.get_y())
    pdf.ln(6)

    def titre_section(texte: str) -> None:
        pdf.ln(2)
        pdf.set_font("Helvetica", "B", 13)
        pdf.set_text_color(*COULEUR_ACCENT)
        pdf.cell(0, 9, _txt(texte), ln=True)
        pdf.set_draw_color(200, 200, 200)
        pdf.set_line_width(0.3)
        pdf.line(20, pdf.get_y(), 190, pdf.get_y())
        pdf.ln(3)

    def ligne_info(label: str, valeur: str) -> None:
        pdf.set_font("Helvetica", "B", 10.5)
        pdf.set_text_color(*COULEUR_LABEL)
        pdf.cell(55, 7, _txt(label))
        pdf.set_font("Helvetica", "", 10.5)
        pdf.set_text_color(*COULEUR_TEXTE)
        pdf.multi_cell(0, 7, _txt(valeur))

    def bloc_texte(valeur: str) -> None:
        pdf.set_font("Helvetica", "", 10.5)
        pdf.set_text_color(*COULEUR_TEXTE)
        pdf.multi_cell(0, 7, _txt(valeur))

    # ÉTAT CIVIL
    titre_section("ETAT CIVIL")
    ligne_info("NOM :", data["nom"].upper())
    ligne_info("Prénom :", data["prenom"])
    ligne_info("Date de naissance :", data["date_naissance"])
    ligne_info("Lieu de naissance :", data["lieu_naissance"])
    ligne_info("Sexe :", data["sexe"])
    ligne_info("Nationalité :", data["nationalite"])
    ligne_info("Situation matrimoniale :", data["situation_matrimoniale"])
    ligne_info("Adresse :", data["adresse"])
    ligne_info("Téléphone :", data["telephone"])
    ligne_info("Email :", data["email"])
    ligne_info("Personne à prévenir :", data["personne_a_prevenir"])

    # CURSUS SCOLAIRE
    titre_section("CURSUS SCOLAIRE")
    bloc_texte(data["cursus_scolaire"])

    # FORMATIONS
    if data.get("formation", "").strip().lower() not in ("aucune", "aucun", ""):
        titre_section("FORMATION(S) COMPLEMENTAIRE(S)")
        bloc_texte(data["formation"])

    # APTITUDES
    titre_section("APTITUDES ET QUALITES")
    bloc_texte(data["aptitudes"])

    # CENTRES D'INTÉRÊT
    titre_section("CENTRES D'INTERET")
    bloc_texte(data["centres_interet"])

    # Fichier temporaire propre
    slug = re.sub(r"[^A-Za-z0-9]+", "_", f"{data['nom']}_{data['prenom']}").strip("_")
    chemin = os.path.join(tempfile.gettempdir(), f"cv_{slug or 'sans_nom'}.pdf")
    pdf.output(chemin)
    return chemin


# ============================================================
# CLAVIERS
# ============================================================


def clavier_confirmation() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(
        types.InlineKeyboardButton("✅ Générer le CV", callback_data="cv_valider"),
        types.InlineKeyboardButton("✏️ Recommencer", callback_data="cv_recommencer"),
    )
    kb.add(types.InlineKeyboardButton("❌ Annuler", callback_data="cv_annuler"))
    return kb


# ============================================================
# HELPERS DE CONVERSATION
# ============================================================


def recapitulatif(data: dict) -> str:
    lignes = ["<b>📋 Vérifie tes informations :</b>\n"]
    for champ in CHAMPS_CV:
        valeur = data.get(champ.cle, "")
        # On tronque les longs blocs pour le récap
        valeur_courte = valeur if len(valeur) <= 120 else valeur[:117] + "..."
        lignes.append(f"• <b>{champ.cle.replace('_', ' ').capitalize()}</b> : {valeur_courte}")
    lignes.append("\nTout est correct ?")
    return "\n".join(lignes)


def envoyer_question(chat_id: int, etape: int) -> None:
    champ = CHAMPS_CV[etape]
    progression = f"Étape {etape + 1}/{len(CHAMPS_CV)}"
    bot.send_message(chat_id, f"<i>{progression}</i>\n\n{champ.question}")


# ============================================================
# COMMANDES
# ============================================================


@bot.message_handler(commands=["start"])
def cmd_start(message: types.Message) -> None:
    uid = message.from_user.id
    credits = db.get_credits(uid)
    bot.reply_to(
        message,
        "👋 <b>Bienvenue sur le générateur de CV !</b>\n\n"
        f"Tu as <b>{credits} crédits</b> (1 CV = {COUT_CV} crédits).\n\n"
        "📄 /cv — Créer ton CV\n"
        "💰 /credits — Voir ton solde\n"
        "❌ /annuler — Arrêter une création en cours\n"
        "ℹ️ /aide — Aide",
    )


@bot.message_handler(commands=["aide", "help"])
def cmd_aide(message: types.Message) -> None:
    bot.reply_to(
        message,
        "<b>Comment ça marche ?</b>\n\n"
        "1️⃣ Tape /cv pour lancer la création.\n"
        "2️⃣ Réponds aux questions une par une.\n"
        "3️⃣ Vérifie le récapitulatif puis valide.\n"
        "4️⃣ Reçois ton CV au format PDF.\n\n"
        f"Chaque CV coûte <b>{COUT_CV} crédits</b>. "
        "Tape /credits pour recharger.",
    )


@bot.message_handler(commands=["credits"])
def cmd_credits(message: types.Message) -> None:
    uid = message.from_user.id
    solde = db.get_credits(uid)
    bot.reply_to(
        message,
        f"💰 Tu as <b>{solde} crédits</b>.\n\n"
        f"Un CV coûte <b>{COUT_CV} crédits</b>.\n\n"
        f"Pour recharger : envoie le montant via Mobile Money au <b>{NUMERO_PAIEMENT}</b>, "
        f"puis transmets ton ID Telegram (<code>{uid}</code>) à l'administrateur "
        "avec la preuve de paiement.",
    )


@bot.message_handler(commands=["annuler", "cancel"])
def cmd_annuler(message: types.Message) -> None:
    set_session(message.from_user.id, None)
    bot.reply_to(message, "❌ Création annulée. Tape /cv pour recommencer.")


@bot.message_handler(commands=["cv"])
def cmd_cv(message: types.Message) -> None:
    uid = message.from_user.id
    solde = db.get_credits(uid)
    if solde < COUT_CV:
        bot.reply_to(
            message,
            f"❗ Crédits insuffisants ({solde}/{COUT_CV}).\n"
            "Tape /credits pour savoir comment recharger.",
        )
        return

    set_session(uid, Session())
    bot.reply_to(message, "✍️ <b>C'est parti !</b> Tu peux taper /annuler à tout moment.")
    envoyer_question(message.chat.id, 0)


@bot.message_handler(commands=["stats"])
def cmd_stats(message: types.Message) -> None:
    if message.from_user.id != ADMIN_ID:
        bot.reply_to(message, "⛔ Commande réservée à l'administrateur.")
        return
    s = db.statistiques()
    bot.reply_to(
        message,
        "<b>📊 Statistiques</b>\n\n"
        f"👥 Utilisateurs : {s['utilisateurs']}\n"
        f"💰 Crédits en circulation : {s['credits_total']}\n"
        f"📄 CV générés : {s['cv_total']}",
    )


@bot.message_handler(commands=["addcredits"])
def cmd_addcredits(message: types.Message) -> None:
    if message.from_user.id != ADMIN_ID:
        bot.reply_to(message, "⛔ Commande réservée à l'administrateur.")
        return
    try:
        _, cible, montant = message.text.split()
        cible_id = int(cible)
        montant = int(montant)
    except ValueError:
        bot.reply_to(message, "Utilisation : <code>/addcredits &lt;id_telegram&gt; &lt;montant&gt;</code>")
        return

    nouveau_solde = db.modifier_credits(cible_id, montant, motif="recharge_admin")
    bot.reply_to(message, f"✅ {montant:+d} crédits pour {cible_id}. Nouveau solde : {nouveau_solde}.")
    try:
        bot.send_message(
            cible_id,
            f"🎉 <b>{montant:+d} crédits</b> ont été appliqués à ton compte !\n"
            f"Nouveau solde : <b>{nouveau_solde}</b>. Tape /cv pour créer ton CV.",
        )
    except Exception as exc:  # l'utilisateur n'a peut-être jamais démarré le bot
        log.warning("Notification crédit impossible pour %s : %s", cible_id, exc)


# ============================================================
# CALLBACKS (boutons de confirmation)
# ============================================================


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("cv_"))
def gerer_callback(call: types.CallbackQuery) -> None:
    uid = call.from_user.id
    session = get_session(uid)
    if session is None or not session.en_confirmation:
        bot.answer_callback_query(call.id, "Session expirée. Tape /cv.")
        return

    if call.data == "cv_annuler":
        set_session(uid, None)
        bot.answer_callback_query(call.id, "Annulé")
        bot.edit_message_text("❌ Création annulée.", call.message.chat.id, call.message.message_id)
        return

    if call.data == "cv_recommencer":
        set_session(uid, Session())
        bot.answer_callback_query(call.id, "On recommence")
        bot.edit_message_text("✏️ On reprend depuis le début.", call.message.chat.id, call.message.message_id)
        envoyer_question(call.message.chat.id, 0)
        return

    if call.data == "cv_valider":
        bot.answer_callback_query(call.id)
        finaliser_cv(uid, call.message.chat.id, call.message.message_id)


def finaliser_cv(uid: int, chat_id: int, message_id: int) -> None:
    session = get_session(uid)
    if session is None:
        return

    # Re-vérification du solde au dernier moment (évite les abus concurrents).
    if db.get_credits(uid) < COUT_CV:
        set_session(uid, None)
        bot.edit_message_text("❗ Crédits insuffisants. Tape /credits.", chat_id, message_id)
        return

    bot.edit_message_text("⏳ Génération de ton CV en cours...", chat_id, message_id)

    chemin_pdf = None
    try:
        chemin_pdf = generer_pdf_cv(session.data)
        nouveau_solde = db.modifier_credits(uid, -COUT_CV, motif="generation_cv")
        db.incrementer_cv(uid)

        with open(chemin_pdf, "rb") as f:
            bot.send_document(chat_id, f, caption="✅ Voici ton CV !")
        bot.send_message(chat_id, f"💰 Il te reste <b>{nouveau_solde}</b> crédits. Merci !")
        log.info("CV généré pour %s (solde=%s)", uid, nouveau_solde)
    except Exception as exc:
        log.exception("Échec de génération du CV pour %s", uid)
        bot.send_message(
            chat_id,
            "⚠️ Une erreur est survenue pendant la génération. "
            "Aucun crédit n'a été débité. Réessaie avec /cv.",
        )
    finally:
        if chemin_pdf and os.path.exists(chemin_pdf):
            try:
                os.remove(chemin_pdf)
            except OSError:
                pass
        set_session(uid, None)


# ============================================================
# GESTION DE LA CONVERSATION (saisie étape par étape)
# ============================================================


@bot.message_handler(func=lambda m: get_session(m.from_user.id) is not None, content_types=["text"])
def suite_cv(message: types.Message) -> None:
    uid = message.from_user.id
    session = get_session(uid)
    if session is None:
        return

    # Anti-spam léger
    maintenant = time.monotonic()
    if maintenant - session.dernier_message < ANTI_SPAM_DELAI:
        return
    session.dernier_message = maintenant

    if session.en_confirmation:
        bot.reply_to(message, "Utilise les boutons ci-dessus pour valider, recommencer ou annuler. 🙂")
        return

    champ = CHAMPS_CV[session.etape]
    reponse = message.text.strip()

    if champ.valider:
        erreur = champ.valider(reponse)
        if erreur:
            bot.reply_to(message, f"⚠️ {erreur}\n\nRéessaie :")
            return

    session.data[champ.cle] = reponse

    if session.etape + 1 < len(CHAMPS_CV):
        session.etape += 1
        set_session(uid, session)
        envoyer_question(message.chat.id, session.etape)
    else:
        session.en_confirmation = True
        set_session(uid, session)
        bot.send_message(message.chat.id, recapitulatif(session.data), reply_markup=clavier_confirmation())


# ============================================================
# DÉMARRAGE
# ============================================================


def main() -> None:
    try:
        me = bot.get_me()
        log.info("Bot @%s démarré. Admin=%s | CV=%s crédits.", me.username, ADMIN_ID, COUT_CV)
    except Exception:
        log.info("Bot démarré.")

    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
        except Exception as exc:
            log.error("Polling interrompu (%s). Redémarrage dans 5s...", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
