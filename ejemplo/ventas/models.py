import uuid
from django.db import models

class Cliente(models.Model):
    unique_id = models.UUIDField(default=uuid.uuid4, unique=True)
    nombre = models.CharField(max_length=100)
    email = models.EmailField(unique=True, null=True)
    activo = models.BooleanField(default=True)

class Factura(models.Model):
    unique_id = models.UUIDField(default=uuid.uuid4, unique=True)
    cliente = models.ForeignKey(Cliente, on_delete=models.PROTECT)
    total = models.DecimalField(max_digits=12, decimal_places=2)
    fecha = models.DateTimeField()
    nota = models.TextField(blank=True, default="")
