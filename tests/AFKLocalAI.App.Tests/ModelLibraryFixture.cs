using System.Runtime.ExceptionServices;
using AFKLocalAI.App;

internal static class ModelLibraryFixture
{
    public static void Run(Action<string, bool> check)
    {
        ExceptionDispatchInfo? error = null;
        var thread = new Thread(() =>
        {
            try { Inspect(check); }
            catch (Exception exception) { error = ExceptionDispatchInfo.Capture(exception); }
        }) { IsBackground = true };
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        if (!thread.Join(TimeSpan.FromSeconds(25))) throw new TimeoutException("Model library fixture did not finish.");
        error?.Throw();
    }

    private static void Inspect(Action<string, bool> check)
    {
        using var window = new Form { ClientSize = new Size(770, 690), ShowInTaskbar = false,
            StartPosition = FormStartPosition.Manual, Location = new Point(-10000, -10000) };
        using var page = new ModelsFitPage();
        window.Controls.Add(page);
        window.Show();
        var controls = Descendants(page).ToArray();
        var search = controls.OfType<TextBox>().SingleOrDefault(c => c.AccessibleName == "Find installed models");
        var filter = controls.OfType<ComboBox>().SingleOrDefault(c => c.AccessibleName == "Installed model filter");
        check("model library has named search and fit filter controls", search is not null && filter is not null);
        if (search is null || filter is null) return;

        var list = controls.OfType<ListView>().Single(c => c.AccessibleName == "Installed model fit");
        var use = controls.OfType<Button>().Single(c => c.AccessibleName == "Use selected installed model");
        var beta = new UtilityModel("beta:latest", "Fits", "Fits the estimate.", "code", "Q4_K_M",
            10, null, null, null, 8192, true, false, false);
        var alpha = beta with { Tag = "alpha:latest", Purpose = "general", Configured = true };
        var gamma = beta with { Tag = "gamma:latest", Verdict = "RAM-assisted", Quantization = "Q8_0" };
        var report = new UtilityReport("Test CPU", 32000000000, [], [beta, alpha, gamma],
            new UtilityRecommendation(beta.Tag, "test fit", "estimate", 8192), null,
            new UtilitySelection(alpha.Tag, null, null, null), "Fresh", []);
        page.ShowReport(report);
        check("model library initially selects the configured source", page.SelectedModel == alpha.Tag);

        search.Text = "CODE q4";
        check("model search matches every term across purpose and quantization",
            list.Items.Count == 1 && list.Items[0].Text == beta.Tag);
        check("filtering away the selected model disables model use", page.SelectedModel is null && !use.Enabled);
        list.Items[0].Selected = true;
        search.Clear();
        page.ShowReport(report with { Models = [gamma, alpha, beta] });
        check("clearing search and refreshing retains an explicit model selection", page.SelectedModel == beta.Tag);

        filter.SelectedIndex = 1;
        check("estimated VRAM filter excludes RAM-assisted models", list.Items.Count == 2);
        filter.SelectedIndex = 2;
        check("configured filter uses reported configuration", list.Items.Count == 1 && list.Items[0].Text == alpha.Tag);
        filter.SelectedIndex = 0;
        search.Text = "no-such-model";
        check("search with no results cannot silently select or use another model", list.Items.Count == 0 && !use.Enabled);
        search.Clear();
        page.SetBusy(true, "Checking…");
        check("filter change cannot reenable model use during a check", !use.Enabled);
        page.SetBusy(false, "Could not refresh the local inventory.");
        check("a failed refresh invalidates actions against the prior inventory", !use.Enabled);
        page.ShowReport(report with { InventoryState = "Unknown" });
        page.SetBusy(false, "Check again after starting AFK AI.");
        check("a non-fresh report cannot enable model use", !use.Enabled);
    }

    private static IEnumerable<Control> Descendants(Control root)
    {
        foreach (Control item in root.Controls)
        {
            yield return item;
            foreach (var child in Descendants(item)) yield return child;
        }
    }
}
