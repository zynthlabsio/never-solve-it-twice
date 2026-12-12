"""Payment charging with client retries (sample repo module)."""


class PaymentProcessor:
    def __init__(self):
        self.charges = []

    def charge(self, amount_cents, idempotency_key):
        receipt = {
            "id": f"ch_{len(self.charges) + 1}",
            "amount_cents": amount_cents,
            "idempotency_key": idempotency_key,
        }
        self.charges.append(receipt)
        return receipt
