"""Accesso DynamoDB per i dati nutrition, isolato per proprietario (sub).

Tutte le chiavi sono costruite qui, da `owner_sub`, in un unico punto (`_key`).
Nessun metodo accetta sub/pk/sk dal chiamante. Solo GetItem/PutItem/DeleteItem/Query.
Mai loggare i valori.
"""

from datetime import date

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError


class NutritionStore:
    def __init__(self, table, owner_sub: str):
        if not isinstance(owner_sub, str) or not owner_sub.strip():
            raise ValueError("owner_sub must be a non-empty string")
        self._table = table
        self._pk = f"USER#{owner_sub}"

    # --- chiavi (unico punto) -------------------------------------------
    def _key(self, sk: str) -> dict:
        return {"pk": self._pk, "sk": sk}

    @staticmethod
    def _meal_sk(day: date, meal_id_hash: str) -> str:
        return f"MEAL#{day.isoformat()}#{meal_id_hash}"

    def _put(self, sk: str, item: dict, **kwargs) -> None:
        # le chiavi sono sempre quelle calcolate qui: l'item del chiamante non le sovrascrive
        self._table.put_item(Item={**item, **self._key(sk)}, **kwargs)

    def _get(self, sk: str) -> dict | None:
        return self._table.get_item(Key=self._key(sk), ConsistentRead=True).get("Item")

    def _query_range(self, lo_sk: str, hi_sk: str) -> list[dict]:
        items: list[dict] = []
        kwargs = {
            "KeyConditionExpression": Key("pk").eq(self._pk) & Key("sk").between(lo_sk, hi_sk),
            "ConsistentRead": True,
        }
        while True:
            resp = self._table.query(**kwargs)
            items.extend(resp.get("Items", []))
            last = resp.get("LastEvaluatedKey")
            if not last:
                return items
            kwargs["ExclusiveStartKey"] = last

    # --- prodotti -------------------------------------------------------
    def put_product(self, name_key: str, item: dict) -> None:
        self._put(f"PROD#{name_key}", item)

    def get_product(self, name_key: str) -> dict | None:
        return self._get(f"PROD#{name_key}")

    # --- pasti ----------------------------------------------------------
    def put_meal(
        self, day: date, meal_id_hash: str, item: dict, *, replay_safe: bool
    ) -> tuple[dict, bool]:
        """Scrive il pasto; con replay_safe e id gia' presente ritorna (esistente, False)."""
        sk = self._meal_sk(day, meal_id_hash)
        kwargs = {"ConditionExpression": "attribute_not_exists(sk)"} if replay_safe else {}
        try:
            self._put(sk, item, **kwargs)
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            existing = self._get(sk)
            if existing is None:  # cancellato nel frattempo: improbabile, non mascherare
                raise
            return existing, False
        return {**item, **self._key(sk)}, True

    def delete_meal(self, day: date, meal_id_hash: str) -> bool:
        try:
            self._table.delete_item(
                Key=self._key(self._meal_sk(day, meal_id_hash)),
                ConditionExpression="attribute_exists(sk)",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def list_meals(self, start: date, end: date) -> list[dict]:
        # '~' (0x7e) sta dopo '#' e dopo gli hex: include tutti i pasti di `end`
        return self._query_range(f"MEAL#{start.isoformat()}", f"MEAL#{end.isoformat()}~")

    # --- peso -----------------------------------------------------------
    def put_weight(self, day: date, kg) -> None:
        self._put(f"WEIGHT#{day.isoformat()}", {"kg": kg})

    def list_weights(self, start: date, end: date) -> list[dict]:
        return self._query_range(f"WEIGHT#{start.isoformat()}", f"WEIGHT#{end.isoformat()}")

    # --- passi e grasso corporeo (import da Salute) -----------------------
    def put_steps(self, day: date, steps: int) -> None:
        self._put(f"STEPS#{day.isoformat()}", {"steps": steps})

    def list_steps(self, start: date, end: date) -> list[dict]:
        return self._query_range(f"STEPS#{start.isoformat()}", f"STEPS#{end.isoformat()}")

    def put_body_fat(self, day: date, pct) -> None:
        self._put(f"BODYFAT#{day.isoformat()}", {"pct": pct})

    # --- puntatore al token di import (uno per utente) -------------------
    def get_import_token_hash(self) -> str | None:
        item = self._get("IMPORT_TOKEN")
        return item["token_hash"] if item else None

    def put_import_token_hash(self, token_hash: str) -> None:
        self._put("IMPORT_TOKEN", {"token_hash": token_hash})

    def delete_import_token_hash(self) -> None:
        self._table.delete_item(Key=self._key("IMPORT_TOKEN"))

    # --- obiettivi ------------------------------------------------------
    def get_goals(self) -> dict | None:
        return self._get("GOALS")

    def put_goals(self, goals: dict) -> None:
        self._put("GOALS", goals)


class ImportStore:
    """Token di import e contatori di rate limit: partizioni proprie, mai quelle utente.

    Le chiavi derivano solo dall'hash del token (SHA-256, 256 bit di entropia: non
    enumerabile). Dall'hash si ricava il `sub` proprietario; nessun dato di salute passa di qui.
    """

    def __init__(self, table):
        self._table = table

    def put_token(self, token_hash: str, owner_sub: str) -> None:
        self._table.put_item(
            Item={"pk": f"IMPORT#{token_hash}", "sk": "TOKEN", "sub": owner_sub}
        )

    def get_owner(self, token_hash: str) -> tuple[str, str] | None:
        """(hash salvato, sub) del token, o None se sconosciuto/revocato."""
        item = self._table.get_item(
            Key={"pk": f"IMPORT#{token_hash}", "sk": "TOKEN"}, ConsistentRead=True
        ).get("Item")
        if not item:
            return None
        return item["pk"].removeprefix("IMPORT#"), item["sub"]

    def delete_token(self, token_hash: str) -> None:
        self._table.delete_item(Key={"pk": f"IMPORT#{token_hash}", "sk": "TOKEN"})

    def hit(self, token_hash: str, window: str, expires_at: int) -> int:
        """Conta una richiesta nella finestra (atomico) e ritorna il totale della finestra."""
        resp = self._table.update_item(
            Key={"pk": f"RATE#{token_hash}", "sk": f"W#{window}"},
            UpdateExpression="ADD n :one SET expires_at = :exp",
            ExpressionAttributeValues={":one": 1, ":exp": expires_at},
            ReturnValues="UPDATED_NEW",
        )
        return int(resp["Attributes"]["n"])
