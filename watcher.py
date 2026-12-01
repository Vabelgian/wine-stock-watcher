#!/usr/bin/env python3
"""
Wine Stock Watcher
Surveille une liste de bouteilles (config.yaml) sur des fiches produit Shopify
(Peak Wines et compatibles) et envoie un e-mail uniquement si un changement
pertinent est détecté (stock, disparition, prix).

Aucune IA / aucun raisonnement : on lit le texte affiché tel quel.
"""

import json
import os
import re
import sys
from pathlib import Path

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.yaml"
STATE_PATH = ROOT / "state.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

# Les mentions de disponibilité Peak Wines sont parfois affichées en dehors
# du formulaire Shopify (ex. "Only 1 left in stock").
STATUS_PATTERNS = [
    ("Sold out", re.compile(r"\bsold\s*out\b|\bout\s*of\s*stock\b", re.IGNORECASE)),
    ("Low stock", re.compile(r"\blow\s*stock\b", re.IGNORECASE)),
    ("In stock", re.compile(r"\bin\s*stock\b|\bavailable\b", re.IGNORECASE)),
]
QUANTITY_PATTERNS = [
    re.compile(r"\bonly\s+(\d+)\s+left\s+in\s+stock\b", re.IGNORECASE),
    re.compile(r"\b(\d+)\s+available\b", re.IGNORECASE),
]
PRICE_PATTERN = re.compile(r"Sale price\s*€\s*([\d]+[.,]\d{2})")


def fetch_bottle(name: str, url: str) -> dict:
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # Peak Wines peut placer l'indication de stock hors du formulaire d'achat.
    # On analyse donc le texte de toute la fiche produit.
    page_text = soup.get_text(" ", strip=True)
    normalized_text = re.sub(r"\s+", " ", page_text)

    quantity = None
    for pattern in QUANTITY_PATTERNS:
        quantity_match = pattern.search(normalized_text)
        if quantity_match:
            quantity = int(quantity_match.group(1))
            break

    status = "Unknown"
    if re.search(r"\bsold\s*out\b|\bout\s*of\s*stock\b", normalized_text, re.IGNORECASE):
        status = "Sold out"
    elif quantity is not None:
        # Une quantité explicitement affichée est plus fiable qu'une mention
        # générique "In stock". Seuil volontairement limité à 3 bouteilles.
        status = "Low stock" if quantity <= 3 else "In stock"
    else:
        for label, pattern in STATUS_PATTERNS:
            if pattern.search(normalized_text):
                status = label
                break

    price = None
    price_match = PRICE_PATTERN.search(normalized_text)
    if price_match:
        price = price_match.group(1).replace(",", ".")
    else:
        meta_price = soup.find("meta", property="product:price:amount")
        if meta_price and meta_price.get("content"):
            price = meta_price["content"].replace(",", ".")

    return {
        "name": name,
        "url": url,
        "status": status,
        "quantity": quantity,
        "price": price,
    }




def load_config() -> list:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data.get("bottles", [])


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as exc:
            # state.json corrompu (ex : édité à la main avec une virgule en trop).
            # On repart d'un état vide plutôt que de tout faire planter :
            # aucune fausse alerte, l'état se reconstruit tout seul au prochain passage.
            print(f"[ATTENTION] state.json illisible ({exc}) : on repart d'un état vide.", file=sys.stderr)
            return {}
    return {}


def save_state(state: dict) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def diff(previous: dict | None, current: dict) -> list:
    """Retourne les changements de stock/prix à notifier."""
    if previous is None:
        # Première exécution : établir une référence sans envoyer de fausse alerte.
        return []

    messages = []
    prev_status = previous.get("status")
    cur_status = current["status"]

    # Unknown ne doit jamais être interprété comme une rupture ou une
    # disponibilité. La première lecture valide sert de nouvelle référence.
    if cur_status != "Unknown":
        if prev_status in (None, "Unknown"):
            # À la première lecture valide, ne pas spammer pour tous les vins,
            # mais signaler immédiatement un stock déjà très limité.
            if cur_status == "Low stock":
                qty = current.get("quantity")
                detail = f" ({qty} bouteille(s) restante(s))" if qty is not None else ""
                messages.append(
                    f"⚠️ {current['name']} : stock déjà limité à la mise en service{detail}."
                )
        elif prev_status != cur_status:
            if cur_status == "Low stock":
                messages.append(f"⚠️ {current['name']} : STOCK LIMITÉ.")
            elif cur_status == "Sold out":
                messages.append(f"❌ {current['name']} est en RUPTURE DE STOCK.")
            elif cur_status == "In stock" and prev_status in ("Low stock", "Sold out"):
                messages.append(f"✅ {current['name']} est DE NOUVEAU EN STOCK.")
            else:
                messages.append(
                    f"ℹ️ {current['name']} : statut changé de '{prev_status}' à '{cur_status}'."
                )

    prev_quantity = previous.get("quantity")
    cur_quantity = current.get("quantity")
    if cur_quantity is not None and prev_quantity is not None and cur_quantity != prev_quantity:
        messages.append(
            f"📦 {current['name']} : quantité disponible passée de "
            f"{prev_quantity} à {cur_quantity} bouteille(s)."
        )

    prev_price = previous.get("price")
    cur_price = current["price"]
    if prev_price is not None and cur_price is not None:
        try:
            if float(cur_price) < float(prev_price):
                messages.append(
                    f"💰 {current['name']} : baisse de prix de {prev_price}€ à {cur_price}€."
                )
        except (ValueError, TypeError):
            pass

    return messages


def send_discord_notification(body: str) -> None:
    webhook_url = os.environ["DISCORD_WEBHOOK_URL"]
    # Discord limite un message à 2000 caractères.
    content = body[:1900]
    resp = requests.post(webhook_url, json={"content": content}, timeout=15)
    resp.raise_for_status()


def main() -> int:
    bottles = load_config()
    state = load_state()

    all_messages = []

    for bottle in bottles:
        name, url = bottle["name"], bottle["url"]
        try:
            current = fetch_bottle(name, url)
        except Exception as exc:  # noqa: BLE001
            print(f"[ERREUR] {name}: {exc}", file=sys.stderr)
            continue

        previous = state.get(name)
        messages = diff(previous, current)
        all_messages.extend(messages)

        if current["status"] == "Unknown":
            print(
                f"[ATTENTION] {name}: disponibilité non reconnue; "
                "l'état précédent est conservé.",
                file=sys.stderr,
            )
            if previous is None:
                state[name] = current
        else:
            state[name] = current

        quantity_label = (
            f", {current['quantity']} bouteille(s)" if current.get("quantity") is not None else ""
        )
        print(f"{name}: {current['status']}{quantity_label} ({current['price']}€)")

    save_state(state)

    if all_messages:
        body = "🍷 **Changement de stock détecté**\n\n" + "\n".join(all_messages)
        send_discord_notification(body)
        print(f"Notification Discord envoyée ({len(all_messages)} changement(s)).")
    else:
        print("Aucun changement à signaler.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
