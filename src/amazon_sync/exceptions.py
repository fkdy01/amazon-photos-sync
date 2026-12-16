class AmazonError(Exception):
    """Erreur generale du connecteur Amazon."""


class AuthenticationError(AmazonError):
    """Session Amazon invalide ou expiree."""


class NotFoundError(AmazonError):
    """Objet Amazon introuvable."""


class TransientError(AmazonError):
    """Erreur temporaire du service Amazon."""

    def __init__(
        self,
        *args,
        retry_after_seconds=None,
        retry_after_present=None,
    ):
        super().__init__(*args)
        self.retry_after_seconds = retry_after_seconds
        self.retry_after_present = retry_after_present


class IntegrityError(AmazonError):
    """Erreur de taille ou de hash."""


class ProtocolError(AmazonError):
    """Reponse Amazon inattendue."""


class UploadUncertainError(AmazonError):
    """Resultat upload incertain : verifier avant reprise."""
