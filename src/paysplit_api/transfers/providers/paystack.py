from paysplit_api.salary.providers.paystack import PaystackProvider


def get_transfer_provider() -> PaystackProvider:
    return PaystackProvider()
