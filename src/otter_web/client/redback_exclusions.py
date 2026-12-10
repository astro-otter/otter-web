"""
Which Redback models the OTTER x Redback page shows, and per-model tweaks.

This is the one file to edit when Redback adds, breaks, or fixes models.
After upgrading redback, re-run

    python scripts/audit_redback_models.py

which evaluates every candidate model and prints suggested updates for
BROKEN_MODELS, MIN_TIME_DAYS, MAX_TIME_DAYS, SLOW_MODELS and LIGHTCURVE_ONLY.
"""

# Redback modules (keys of redback.model_library.modules_dict) to draw models
# from, and the category name shown on the page. A module that is not listed
# here is never shown, so new Redback modules stay hidden until added.
INCLUDED_MODULES = {
    "supernova_models": "Supernova",
    "tde_models": "TDE",
    "kilonova_models": "Kilonova",
    "afterglow_models": "Afterglow",
    "general_synchrotron_models": "Synchrotron",
    "magnetar_driven_ejecta_models": "Magnetar-driven",
    "shock_powered_models": "Shock-powered",
    "stellar_interaction_models": "Stellar interaction",
    "phenomenological_models": "Phenomenological",
    "combined_models": "Combined",
    "spectral_models": "Spectral",
}
# Not included, and why:
#   prompt_models                     GRB prompt emission, outputs counts
#   magnetar_models                   bolometric luminosity only
#   integrated_flux_afterglow_models  band-integrated flux, not flux density
#   extinction_models, phase_models   wrappers around other models
#   gaussianprocess_models            not a physical model
#   fireball_models                   no priors in redback

# Modules whose models take a wavelength/energy array instead of time; these
# can only be drawn as an SED.
SPECTRAL_MODULES = {"spectral_models"}

# Modules whose models default to the SED view rather than a light curve.
SED_DEFAULT_MODULES = {"general_synchrotron_models", "spectral_models"}

# Name patterns (fnmatch style) that are always excluded: these models
# output bolometric luminosity rather than a flux density.
EXCLUDED_PATTERNS = (
    "*_bolometric",
    "*bolometric_*",
    "*_lnu",
    "*luminosity*",
)

# Models excluded by choice, with the reason. The audit never re-checks these.
EXCLUDED_MODELS = {
    # line profiles are normalised shapes, not fluxes
    "p_cygni_profile": "normalised line profile",
    "elementary_p_cygni_profile": "normalised line profile",
    "synow_line_model": "normalised line profile",
    "gaussian_line_profile": "normalised line profile",
    "lorentzian_line_profile": "normalised line profile",
    "voigt_profile": "normalised line profile",
    # bolometric luminosity, though the name does not say so
    "basic_magnetar": "bolometric luminosity",
    "magnetar_only": "bolometric luminosity",
    "general_magnetar_slsn": "bolometric luminosity",
    "trapped_magnetar": "bolometric luminosity",
    # achromatic shapes in arbitrary units, written for redback's phase models
    "bazin_sne": "achromatic, arbitrary units",
    "villar_sne": "achromatic, arbitrary units",
    "exp_rise_powerlaw_decline": "achromatic, arbitrary units",
    "two_component_powerlaw": "achromatic, arbitrary units",
    "three_component_powerlaw": "achromatic, arbitrary units",
    "four_component_powerlaw": "achromatic, arbitrary units",
    "five_component_powerlaw": "achromatic, arbitrary units",
    "six_component_powerlaw": "achromatic, arbitrary units",
    # too slow for interactive use (seconds per light curve)
    "afterglow_kilonova_sed": "too slow (> 3 s per light curve)",
    "sn1998bw_template_with_extrapolation": "too slow (> 2 s per light curve)",
}

# Models that currently fail in redback, with the reason. The audit script
# re-checks these and reports any that start working.
BROKEN_MODELS = {
    "jetsimpy_gaussian": "requires the jetsimpy package",
    "jetsimpy_powerlaw": "requires the jetsimpy package",
    "jetsimpy_tophat": "requires the jetsimpy package",
    "vegas_gaussian": "requires the VegasAfterglow package",
    "vegas_powerlaw": "requires the VegasAfterglow package",
    "vegas_tophat": "requires the VegasAfterglow package",
    "fitted": "requires the fitted package",
    "typeII_photosphere_properties": "surrogate data file missing from redback_surrogates",
    "typeII_surrogate_sarin25": "surrogate data file missing from redback_surrogates",
    "vegas_powerlaw_wing": "prior is missing required parameters",
    "vegas_step_powerlaw": "prior is missing required parameters",
    "vegas_two_component": "prior is missing required parameters",
    "fitted_exp_decay": "prior is missing a_bh",
    "fitted_pl_decay": "prior is missing a_bh",
    "blackbody_spectrum_with_p_cygni_lines": "prior is missing required parameters",
    "salt2": "only accepts a single frequency",
    "kilonova_afterglow_nakarpiran": "no finite output at the prior midpoint or 40 prior draws",
    "pwn": "no finite output at the prior midpoint or 40 prior draws",
    "smooth_evolving_blackbody": "no finite output at the prior midpoint or 40 prior draws",
}

# Valid time range (source-frame days) for models built on a finite grid.
# Outside it they raise "x_new is above/below the interpolation range".
# Models not in MAX_TIME_DAYS fall back to redback's max_time_days metadata.
MIN_TIME_DAYS = {
    "csm_shock_breakout": 0.01,
    "nicholl_bns": 0.01,
    "nickelmixing": 0.03,
    "power_law_stratified_kilonova": 0.03,
    "shockcooling_morag": 0.01,
    "shockcooling_sapirandwaxman": 0.01,
    "tophat_and_twolayerstratified": 0.03,
    "two_layer_stratified_kilonova": 0.03,
}
MAX_TIME_DAYS = {
    "general_metzger_magnetar_driven": 100,
    "general_metzger_magnetar_driven_evolution": 100,
    "general_metzger_magnetar_driven_thermalisation": 100,
    "metzger_kilonova_model": 80,
    "metzger_magnetar_driven_kilonova_model": 100,
    "mosfit_kilonova": 80,
    "mosfit_rprocess": 80,
    "nickelmixing": 300,
    "shockcooling_morag": 60,
    "shockcooling_sapirandwaxman": 60,
    "one_comp_kne_rosswog_heatingrate": 80,
    "one_component_ejecta_relation": 80,
    "one_component_ejecta_relation_projection": 80,
    "one_component_kilonova_model": 80,
    "one_component_nsbh_ejecta_relation": 80,
    "three_component_kilonova_model": 80,
    "two_comp_kne_rosswog_heatingrate": 80,
    "polytrope_eos_two_component_bns": 6,
    "tophat_and_twocomponent": 6,
    "two_component_bns_ejecta_relation": 6,
    "two_component_kilonova_model": 6,
    "two_component_kilonova_with_cocoon": 6,
    "two_component_nsbh_ejecta_relation": 6,
}

# Models too slow to re-evaluate while a slider is being dragged; the plot
# only updates when the slider is released.
SLOW_MODELS = {
    "bulla_bns_kilonova",
    "bulla_nsbh_kilonova",
    "kasen_bns_kilonova",
    "kilonova_afterglow_redback",
    "tophat_from_emulator",
    # numba afterglow models: ~0.5 s per band near on axis
    "alternativepowerlaw_redback",
    "alternativepowerlaw_redback_refreshed",
    "doublegaussian_redback",
    "doublegaussian_redback_refreshed",
    "gaussian_redback",
    "gaussian_redback_refreshed",
    "powerlaw_redback",
    "powerlaw_redback_refreshed",
    "tophat_redback",
    "tophat_redback_refreshed",
    "twocomponent_redback",
    "twocomponent_redback_refreshed",
}

# Models whose SED view fails (they need a time series to evaluate).
LIGHTCURVE_ONLY = set()

# Default values (in the model's own units, not log10) for parameters with
# these names in any model, replacing the prior midpoint. The midpoint
# viewing angle (0.8 rad) and energy (1e49 erg) make afterglows very faint.
GLOBAL_DEFAULTS = {
    "thv": 0.01,  # near on axis (some emulators take log(thv))
    "loge0": 52.0,
}

# Per-model default values (model units, not log10), applied after
# GLOBAL_DEFAULTS, for models that fail or look odd at the prior midpoint.
DEFAULT_OVERRIDES = {
    # eta = 1 (the prior midpoint) divides by zero; 2 is a steady wind
    "csm_interaction": {"eta": 2.0},
    "csm_nickel": {"eta": 2.0},
    # from scripts/audit_redback_models.py: the prior midpoint gives no ejecta
    "one_component_ejecta_relation_projection": {"mass_1": 1.34, "mass_2": 1.86, "lambda_1": 2880.0, "lambda_2": 4330.0, "kappa": 14.8, "temperature_floor": 4530.0},
    "one_component_nsbh_ejecta_relation": {"mass_bh": 10.0, "mass_ns": 1.82, "chi_bh": 0.853, "lambda_ns": 2930.0, "kappa": 19.9, "temperature_floor": 538.0},
    "polytrope_eos_two_component_bns": {"mass_1": 1.65, "mass_2": 1.62, "log_p": 33.7, "gamma_1": 2.1, "gamma_2": 3.49, "gamma_3": 3.47, "zeta": 0.218, "vej_2": 0.275, "kappa_1": 7.16, "kappa_2": 3.54, "tf_1": 3750.0, "tf_2": 3450.0},
    "two_component_nsbh_ejecta_relation": {"mass_bh": 7.99, "mass_ns": 1.35, "chi_bh": 0.926, "lambda_ns": 1190.0, "zeta": 0.241, "vej_2": 0.263, "kappa_1": 15.1, "kappa_2": 26.3, "tf_1": 156.0, "tf_2": 1170.0},
}
