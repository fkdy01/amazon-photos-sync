class AmazonError(Exception):
    """Erreur generale du connecteur Amazon."""


class AuthenticationError(AmazonError):
    """Session Amazon invalide ou expiree."""


class NotFoundError(AmazonError):
    """Objet Amazon introuvable."""


class TransientError(AmazonError):
    """Erreur temporaire du service Amazon."""


class IntegrityError(AmazonError):
    """Erreur de taille ou de hash."""


class ProtocolError(AmazonError):
    """Reponse Amazon inattendue."""


class UploadUncertainError(AmazonError):
    """Resultat upload incertain : verifier avant reprise."""
