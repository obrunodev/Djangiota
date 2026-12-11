from django.core.management.base import BaseCommand

from apps.loans.services.payments import sync_overdue_for_company


class Command(BaseCommand):
    help = 'Atualiza o status de notas promissórias vencidas e sincroniza os borderôs.'

    def handle(self, *args, **options):
        result = sync_overdue_for_company()
        self.stdout.write(
            self.style.SUCCESS(
                f"Sincronização concluída: {result['updated_payments']} promissória(s) "
                f"e {result['updated_loans']} borderô(s) marcados como vencidos."
            )
        )
