$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://+:9999/")
$listener.Start()

while ($listener.IsListening) {
    $context = $listener.GetContext()
    $context.Response.StatusCode = 200
    $context.Response.Close()
    schtasks /run /tn "LaunchZwift"
}