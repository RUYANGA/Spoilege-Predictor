"""
Train the days-left model from finished batches (those with a real spoil time).

    pip install scikit-learn joblib
    python manage.py train_model

Every 6 hours of each finished batch becomes one training example, using the same
features the live prediction uses. Models are tested on batches they have never seen
and must beat the baseline (average shelf life - days stored) on MAE.
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from monitor import services
from monitor.models import Batch


class Command(BaseCommand):
    help = "Train and save the days-left regression model."

    def handle(self, *args, **opts):
        try:
            import joblib
            from sklearn.ensemble import RandomForestRegressor
            from sklearn.linear_model import LinearRegression
            from sklearn.metrics import mean_absolute_error
            from sklearn.model_selection import GroupKFold
        except ImportError:
            raise CommandError("Install the ML extras first:  pip install scikit-learn joblib")

        X, y, groups, base = [], [], [], []
        finished = Batch.objects.filter(spoiled_at__isnull=False)
        for b in finished:
            ts = b.stored_at + timedelta(hours=6)
            while ts < b.spoiled_at:
                r = b.readings.filter(ts__lte=ts).order_by("-ts").first()
                if r:
                    f = services.compute_features(b, r)
                    X.append([f[k] for k in services.FEATURE_ORDER])
                    y.append((b.spoiled_at - r.ts).total_seconds() / 86400)
                    groups.append(b.id)
                    base.append(max(b.shelf_life_days - f["day"], 0))
                ts += timedelta(hours=6)

        n_batches = len(set(groups))
        if n_batches < 3:
            raise CommandError(f"Need at least 3 finished batches, found {n_batches}. "
                               "Mark batches as spoiled on their page when the photo shows they are.")

        self.stdout.write(f"{len(X)} examples from {n_batches} finished batches")
        self.stdout.write(f"  Baseline           MAE {mean_absolute_error(y, base):.2f} days")

        models = {
            "Linear regression": LinearRegression(),
            "Random forest": RandomForestRegressor(n_estimators=200, min_samples_leaf=2, random_state=0),
        }
        cv = GroupKFold(n_splits=min(5, n_batches))
        scores = {}
        for name, model in models.items():
            errs = []
            for tr, te in cv.split(X, y, groups):
                model.fit([X[i] for i in tr], [y[i] for i in tr])
                errs.append(mean_absolute_error([y[i] for i in te], model.predict([X[i] for i in te])))
            scores[name] = sum(errs) / len(errs)
            self.stdout.write(f"  {name:<18} MAE {scores[name]:.2f} days (unseen batches)")

        best_name = min(scores, key=scores.get)
        best = models[best_name].fit(X, y)
        settings.MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(best, settings.MODEL_PATH)
        self.stdout.write(self.style.SUCCESS(
            f"Saved {best_name} to {settings.MODEL_PATH}. Restart the server to use it."
        ))
